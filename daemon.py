"""
PLC 주기 스캔 데몬.

devices[] 각각에 대해 워커 스레드를 띄워
연결 → 주소 읽기 → MsgDataDTO 조립 → emit_data()(ZeroMQ PUB) 순으로 돈다.
연결 실패/끊김은 프로세스를 종료하지 않고 재연결한다.
"""

from __future__ import annotations

import logging
import queue
import signal
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from client.addr import (
    addr_in_ranges,
    apply_word_bit,
    as_signed16,
    as_unsigned16,
    extract_word_bit,
    parse_addr_span,
    parse_plc_addr,
)
from client.base_client import BaseClient
from client.errors import ClientError, to_client_error
from client.mc_client import McClient
from client.modbus_map import (
    ModbusRegisterSpec,
    assert_modbus_word_device,
    resolve_modbus_register,
)
from client.modbus_rtu_client import ModbusRtuClient
from client.modbus_tcp_client import ModbusTcpClient
from client.scan_decode import (
    MODBUS_MAX_REGISTERS,
    decode_scan_words,
    soft_addr_error_code,
)
from client.xgt_client import XgtClient
from config import save_devices, settings
from model.client_model import DeviceSettings, ModbusMapSettings, Settings
from model.error_model import ClientErrorCategory, ClientErrorCode
from model.protocol_model import (
    MsgAckDTO,
    MsgAckStatusEnum,
    MsgCmdREnum,
    MsgCmdRDTO,
    MsgCmdWDTO,
    MsgCmdWEnum,
    MsgDataDTO,
    MsgHealthDTO,
    MsgSampleDTO,
    MsgTypeEnum,
    MsgWriteItemDTO,
    ProtocolHeaderDTO,
)
from model.scan_model import (
    ScanPoint,
    ScanPointType,
    legacy_addr_to_scan_point,
    resolve_scan_points,
)
from zeromq_client.zmq_client import ZeroMqClient

logger = logging.getLogger(__name__)

_running = True
_zmq: ZeroMqClient | None = None
_device_adapter = TypeAdapter(DeviceSettings)


# cmd_w 한 번에 쓸 수 있는 항목 수. 현재는 1워드만 허용한다.
WRITE_MAX_ITEMS = 1
# 워커 큐에 쌓아 둘 수 있는 cmd_w 수
WRITE_QUEUE_MAX = 32
# 중복 수신(재전송) 방지용으로 기억할 최근 cmd_w ACK 수
WRITE_DEDUPE_MAX = 128


@dataclass
class PendingWrite:
    """검증을 통과해 워커 스레드가 실행할 cmd_w 한 건."""

    msg_id: UUID
    gateway_address: str
    device_key: str
    action: MsgCmdWEnum
    items: list[MsgWriteItemDTO]
    # time.monotonic() 기준. 이 시각을 넘기면 실행하지 않고 폐기한다.
    deadline: float


@dataclass
class DeviceSlot:
    """디바이스 워커가 공유하는 최신 설정·리로드 신호."""

    device: DeviceSettings
    lock: threading.Lock = field(default_factory=threading.Lock)
    reload: threading.Event = field(default_factory=threading.Event)
    # PLC 클라이언트는 워커 스레드만 만진다. cmd_w 는 이 큐로 넘겨 워커가 실행한다.
    write_queue: "queue.Queue[PendingWrite]" = field(
        default_factory=lambda: queue.Queue(maxsize=WRITE_QUEUE_MAX)
    )
    write_event: threading.Event = field(default_factory=threading.Event)
    # 워커가 PLC에 연결돼 스캔 루프를 도는 동안만 set
    connected: threading.Event = field(default_factory=threading.Event)
    # 워커 스레드 전용: msg_id → 최근 ACK (같은 cmd_w 재수신 시 다시 쓰지 않고 ACK만 재발행)
    recent_write_acks: "OrderedDict[UUID, MsgAckDTO]" = field(
        default_factory=OrderedDict
    )


def _on_signal(signum, frame):
    """종료 시그널을 받아 메인 루프 플래그를 내린다."""
    global _running
    _running = False


def build_client(device: DeviceSettings) -> BaseClient:
    """mode에 맞는 PLC 클라이언트를 생성한다."""
    if device.mode == "modbus_tcp":
        return ModbusTcpClient(device)
    if device.mode == "modbus_rtu":
        return ModbusRtuClient(device)
    if device.mode == "mc":
        return McClient(device)
    if device.mode == "xgt":
        return XgtClient(device)  # type: ignore[return-value]
    raise ValueError(
        f"알 수 없는 mode: {device.mode} "
        "(modbus_tcp, modbus_rtu, mc 또는 xgt)"
    )


def now_ms() -> int:
    """현재 시각을 epoch 밀리초로 반환한다."""
    return int(time.time() * 1000)


def _as_client_error(exc: BaseException) -> ClientError:
    """예외를 ClientError로 정규화한다."""
    return exc if isinstance(exc, ClientError) else to_client_error(exc)


def _as_error_code(value: str | None) -> ClientErrorCode:
    """와이어의 코드 문자열을 ClientErrorCode로 되돌린다."""
    try:
        return ClientErrorCode(value)
    except ValueError:
        return ClientErrorCode.UNKNOWN


def _sleep_interruptible(
    seconds: float,
    wake: threading.Event | None = None,
    also: threading.Event | None = None,
) -> None:
    """종료 시그널(및 선택적 wake/also)에 끊길 수 있게 짧게 나눠 잔다."""
    deadline = time.monotonic() + max(0.0, seconds)
    step = 0.05 if also is not None else 0.2
    while _running:
        if wake is not None and wake.is_set():
            break
        if also is not None and also.is_set():
            break
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        time.sleep(min(step, remain))


def _safe_close(client: BaseClient) -> None:
    """PLC 연결을 best-effort로 닫는다."""
    try:
        client.close()
    except Exception as e:
        logger.debug("close failed: %s", e)


def _modbus_map_settings(client: BaseClient) -> ModbusMapSettings:
    """Modbus TCP/RTU 클라이언트의 D/R 매핑 설정."""
    settings = getattr(client, "settings", None)
    if settings is None or not isinstance(settings, ModbusMapSettings):
        raise ClientError(
            ClientErrorCode.UNSUPPORTED_ADDR,
            "Modbus 매핑 설정 없음",
        )
    return settings


def _read_modbus_word(client: BaseClient, spec: ModbusRegisterSpec) -> int:
    """ModbusRegisterSpec에 따라 워드 1개를 읽는다 (raw 16bit)."""
    if spec.register_kind == "holding":
        return as_unsigned16(client.read_holding_registers(spec.index, count=1)[0])
    return as_unsigned16(client.read_input_registers(spec.index, count=1)[0])


def _write_modbus_word(client: BaseClient, spec: ModbusRegisterSpec, value: int) -> None:
    """ModbusRegisterSpec에 따라 워드 1개를 쓴다 (input 영역은 불가)."""
    if spec.register_kind == "input":
        raise ClientError(
            ClientErrorCode.UNSUPPORTED_ADDR,
            f"Input Register({spec.plc_kind}{spec.plc_num})는 쓰기 불가",
        )
    client.write_register(spec.index, as_unsigned16(value))


def read_addr(client: BaseClient, addr: str) -> int:
    """주소 문자열 한 건을 읽어 정수로 반환한다.
    워드 값은 signed 16bit(-32768–32767), 워드.비트는 0/1.
    """
    # MC/XGT: D/R/M/X… 문자열을 그대로 디바이스 지정
    if hasattr(client, "read_device"):
        _, _, bit = parse_plc_addr(addr)
        val = int(client.read_device(addr, 1)[0])
        return val if bit is not None else as_signed16(val)

    kind, num, bit = parse_plc_addr(addr)
    map_settings = _modbus_map_settings(client)
    spec = resolve_modbus_register(kind, num, map_settings)
    word = _read_modbus_word(client, spec)
    if bit is None:
        return as_signed16(word)
    assert_modbus_word_device(kind, addr)
    return extract_word_bit(word, bit)


def write_addr(client: BaseClient, addr: str, value: int) -> None:
    """주소 문자열 한 건에 값을 쓴다.
    워드 쓰기는 signed/unsigned 모두 16bit로 정규화한다.
    D100.5 / D800.A 는 읽기-수정-쓰기로 해당 비트만 반영한다.
    """
    if hasattr(client, "write_device"):
        _, _, bit = parse_plc_addr(addr)
        out = int(value) if bit is not None else as_unsigned16(value)
        client.write_device(addr, [out])
        return

    kind, num, bit = parse_plc_addr(addr)
    map_settings = _modbus_map_settings(client)
    spec = resolve_modbus_register(kind, num, map_settings)
    if bit is None:
        _write_modbus_word(client, spec, value)
        return
    assert_modbus_word_device(kind, addr)
    word = _read_modbus_word(client, spec)
    _write_modbus_word(client, spec, apply_word_bit(word, bit, value))


def _read_modbus_words(
    client: BaseClient,
    spec: ModbusRegisterSpec,
    count: int,
) -> list[int]:
    """연속 레지스터를 읽는다. 125워드 초과 시 청크 분할."""
    if count < 1:
        raise ClientError(
            ClientErrorCode.ADDR_FORMAT_INVALID,
            f"Modbus 읽기 count 오류: {count}",
        )
    out: list[int] = []
    index = spec.index
    remaining = count
    while remaining > 0:
        n = min(MODBUS_MAX_REGISTERS, remaining)
        if spec.register_kind == "holding":
            chunk = client.read_holding_registers(index, count=n)
        else:
            chunk = client.read_input_registers(index, count=n)
        if len(chunk) < n:
            raise ClientError(
                ClientErrorCode.READ_FAILED,
                f"Modbus 레지스터 수 부족: want={n} got={len(chunk)} "
                f"index={index}",
            )
        out.extend(as_unsigned16(v) for v in chunk[:n])
        index += n
        remaining -= n
    return out


def _read_modbus_scan_point(client: BaseClient, point: ScanPoint) -> int | str:
    """Modbus TCP/RTU 에서 ScanPoint 한 건을 디코드한다."""
    span = parse_addr_span(point.addr)
    endian = getattr(getattr(client, "settings", None), "word_endian", "le")
    if point.type is ScanPointType.BIT:
        return read_addr(client, point.addr)
    if point.type is ScanPointType.WORD:
        return read_addr(client, point.addr)

    assert_modbus_word_device(span.kind, point.addr)
    map_settings = _modbus_map_settings(client)
    start_spec = resolve_modbus_register(span.kind, span.start, map_settings)
    end_spec = resolve_modbus_register(span.kind, span.end, map_settings)
    if start_spec.register_kind != end_spec.register_kind:
        raise ClientError(
            ClientErrorCode.INVALID_CONFIG,
            f"구간 레지스터 종류 불일치: {point.addr}",
        )
    if end_spec.index - start_spec.index + 1 != span.word_count:
        raise ClientError(
            ClientErrorCode.ADDR_OUT_OF_RANGE,
            f"Modbus 인덱스가 비연속: {point.addr} "
            f"(start_idx={start_spec.index}, end_idx={end_spec.index})",
        )
    words = _read_modbus_words(client, start_spec, span.word_count)
    return decode_scan_words(words, point, endian=endian)


def _addr_soft_error_code(err: ClientError, *, write: bool) -> str:
    """번지 soft-fail용 에러 코드 문자열을 고른다."""
    code = soft_addr_error_code(err)
    if code != ClientErrorCode.ADDR_READ_FAILED.value:
        return code
    return (
        ClientErrorCode.ADDR_WRITE_FAILED.value
        if write
        else ClientErrorCode.ADDR_READ_FAILED.value
    )


def read_sample(client: BaseClient, addr: str) -> MsgSampleDTO:
    """단건 샘플을 읽고, 비연결 오류는 sample.error에 담는다 (레거시 word|bit)."""
    try:
        _, _, bit = parse_plc_addr(addr)
        point_type = ScanPointType.BIT if bit is not None else ScanPointType.WORD
        return MsgSampleDTO(
            addr=addr,
            type=point_type,
            value=read_addr(client, addr),
            error=None,
        )
    except Exception as e:
        err = _as_client_error(e)
        if err.code.requires_reconnect:
            raise err from e
        logger.warning(
            "addr read soft-fail %s: %s(%s) %s",
            addr,
            err.code.value,
            err.code.label,
            err.detail or err,
        )
        return MsgSampleDTO(
            addr=addr,
            value=None,
            error=_addr_soft_error_code(err, write=False),
        )


def read_sample_point(client: BaseClient, point: ScanPoint) -> MsgSampleDTO:
    """ScanPoint 단건 읽기 (모든 모드: word/bit/int/ascii)."""
    try:
        if hasattr(client, "read_scan_point"):
            value = client.read_scan_point(point)
        else:
            value = _read_modbus_scan_point(client, point)
        return _sample_dto(point, value=value, error=None)
    except Exception as e:
        err = _as_client_error(e)
        if err.code.requires_reconnect:
            raise err from e
        logger.warning(
            "addr read soft-fail %s: %s(%s) %s",
            point.addr,
            err.code.value,
            err.code.label,
            err.detail or err,
        )
        return _sample_dto(
            point,
            value=None,
            error=_addr_soft_error_code(err, write=False),
        )


def read_samples(
    client: BaseClient,
    points: list[ScanPoint],
) -> list[MsgSampleDTO]:
    """스캔 포인트 목록을 읽어 샘플 리스트를 만든다.

    XGT 는 read_scan_samples 로 블록/점단위 일괄 처리.
    """
    read_scan = getattr(client, "read_scan_samples", None)
    if callable(read_scan):
        return _read_scan_samples_bulk(client, points, read_scan)
    return [read_sample_point(client, p) for p in points]


def _read_scan_samples_bulk(
    _client: BaseClient,
    points: list[ScanPoint],
    read_scan,
) -> list[MsgSampleDTO]:
    try:
        rows = read_scan(points)
    except Exception as e:
        err = _as_client_error(e)
        if err.code.requires_reconnect:
            raise err from e
        logger.warning(
            "bulk read soft-fail: %s(%s) %s",
            err.code.value,
            err.code.label,
            err.detail or err,
        )
        code = _addr_soft_error_code(err, write=False)
        return [_sample_dto(p, value=None, error=code) for p in points]

    out: list[MsgSampleDTO] = []
    for point, (addr, point_type, value, err_code) in zip(points, rows, strict=True):
        if err_code is None:
            out.append(
                _sample_dto(point, addr=addr, point_type=point_type, value=value, error=None)
            )
            continue
        logger.warning("addr read soft-fail %s: %s", addr, err_code)
        out.append(
            _sample_dto(point, addr=addr, point_type=point_type, value=None, error=err_code)
        )
    return out


def _sample_dto(
    point: ScanPoint,
    *,
    value: int | str | None,
    error: str | None,
    addr: str | None = None,
    point_type: ScanPointType | None = None,
) -> MsgSampleDTO:
    """스캔 포인트를 DATA 샘플로 만든다. name 은 주소 의미 라벨로만 싣는다."""
    return MsgSampleDTO(
        addr=addr if addr is not None else point.addr,
        name=point.name,
        type=point_type if point_type is not None else point.type,
        value=value,
        error=error,
    )


def write_item(client: BaseClient, item: MsgWriteItemDTO) -> MsgWriteItemDTO:
    """단건 쓰고, 비연결 오류는 item.error에 담는다."""
    try:
        write_addr(client, item.addr, item.value)
        return MsgWriteItemDTO(addr=item.addr, value=item.value, error=None)
    except Exception as e:
        err = _as_client_error(e)
        if err.code.requires_reconnect:
            raise err from e
        logger.warning(
            "addr write soft-fail %s: %s(%s) %s",
            item.addr,
            err.code.value,
            err.code.label,
            err.detail or err,
        )
        return MsgWriteItemDTO(
            addr=item.addr,
            value=item.value,
            error=_addr_soft_error_code(err, write=True),
        )


def write_items(
    client: BaseClient, items: list[MsgWriteItemDTO]
) -> list[MsgWriteItemDTO]:
    """쓰기 항목 목록을 순회 처리한다."""
    return [write_item(client, item) for item in items]


def build_write_ack(
    *,
    ref_msg_id: UUID,
    device_key: str,
    action: MsgCmdWEnum,
    results: list[MsgWriteItemDTO],
) -> MsgAckDTO:
    """쓰기 결과로 ACK 메시지를 조립한다."""
    failed = [r for r in results if r.error]
    if not failed:
        status = MsgAckStatusEnum.OK
        code = ClientErrorCode.OK
        reason = None
    else:
        status = MsgAckStatusEnum.ERROR
        code = _as_error_code(failed[0].error)
        reason = failed[0].error
    return MsgAckDTO(
        ref_msg_id=ref_msg_id,
        device_key=device_key,
        action=action,
        status=status,
        code=code,
        reason=reason,
        applied_ms=now_ms(),
        results=results,
    )


def emit_data(cfg: Settings, body: MsgDataDTO) -> None:
    """스캔 데이터 메시지를 발행한다."""
    _emit_protocol(
        cfg,
        msg_type=MsgTypeEnum.DATA,
        body=body.model_dump(mode="json"),
    )


def emit_health(cfg: Settings, body: MsgHealthDTO) -> None:
    """헬스 메시지를 발행한다."""
    _emit_protocol(
        cfg,
        msg_type=MsgTypeEnum.HEALTH,
        body=body.model_dump(mode="json"),
    )


def emit_ack(
    cfg: Settings,
    body: MsgAckDTO,
    *,
    gateway_address: str,
) -> None:
    """ACK 메시지를 발행한다. gateway_address는 요청 SUB 헤더 값을 에코한다."""
    _emit_protocol(
        cfg,
        msg_type=MsgTypeEnum.ACK,
        body=body.model_dump(mode="json"),
        gateway_address=gateway_address,
    )


def _emit_protocol(
    cfg: Settings,
    *,
    msg_type: MsgTypeEnum,
    body: dict,
    gateway_address: str | None = None,
) -> None:
    """헤더를 씌워 로그하고 ZeroMQ PUB으로 보낸다."""
    # devices[].device_key → collector_address / topic 세그먼트
    collector_address = body.get("device_key")
    if not collector_address:
        raise ValueError(f"{msg_type.value} body에 device_key(collector_address) 없음")
    # ACK 등 요청 응답은 SUB 헤더의 gateway_address를 주입.
    # data/health는 요청 컨텍스트가 없어 env 기본값을 쓴다.
    header = ProtocolHeaderDTO(
        msg_id=uuid4(),
        gateway_address=gateway_address or cfg.app.gateway_address,
        collector_address=str(collector_address),
        msg_type=msg_type,
        msg_body=body,
        timestamp_ms=now_ms(),
    )
    logger.info("[%s] %s", msg_type.value.upper(), header.model_dump_json())
    zmq = _zmq
    if zmq is None:
        return
    try:
        zmq.send(header)
    except Exception as e:
        err = _as_client_error(e)
        logger.warning(
            "zmq pub failed: %s(%s) %s",
            err.code.value,
            err.code.label,
            err.detail or err,
        )


def _emit_device_health(
    cfg: Settings,
    device_key: str,
    *,
    device_ok: bool,
    reason: str | None = None,
) -> None:
    """디바이스 연결 상태를 health로 발행한다."""
    emit_health(
        cfg,
        MsgHealthDTO(
            device_key=device_key,
            ipc_ok=True,
            device_ok=device_ok,
            reason=reason,
            observed_ms=now_ms(),
        ),
    )


def device_scan_points(device: DeviceSettings) -> list[ScanPoint]:
    """디바이스에서 유효 스캔 포인트 목록을 고른다 (scan 우선)."""
    return resolve_scan_points(
        scan=getattr(device, "scan", None),
        scan_addresses=getattr(device, "scan_addresses", None),
    )


def scan_once(
    device: DeviceSettings,
    client: BaseClient,
) -> MsgDataDTO:
    """스캔 포인트들을 한 번 읽어 MsgDataDTO를 만든다."""
    samples = read_samples(client, device_scan_points(device))
    return MsgDataDTO(
        device_key=device.device_key,
        sample_ms=now_ms(),
        samples=samples,
    )


def ensure_connected(
    cfg: Settings,
    device: DeviceSettings,
    client: BaseClient,
    reconnect_s: float,
    *,
    wake: threading.Event | None = None,
) -> Literal["ok", "stop", "reload"]:
    """연결될 때까지 재시도한다.

    Returns:
        ok: 연결 성공
        stop: 프로세스 종료 신호
        reload: SET_DEVICE 등으로 wake가 set됨 → 호출측에서 client 재생성
    """
    while _running:
        if wake is not None and wake.is_set():
            return "reload"
        try:
            client.connect()
            logger.info("[%s] connected: %s", device.device_key, client._target())
            _emit_device_health(cfg, device.device_key, device_ok=True)
            return "ok"
        except ClientError as e:
            logger.error(
                "[%s] connect failed: %s(%s) %s",
                device.device_key,
                e.code.value,
                e.code.label,
                e.detail or e,
            )
            _emit_device_health(
                cfg, device.device_key, device_ok=False, reason=e.code.value
            )
            _safe_close(client)
            # reconnect sleep 중 SET_DEVICE가 오면 즉시 빠져나가 client를 다시 만든다
            _sleep_interruptible(reconnect_s, wake=wake)
            if wake is not None and wake.is_set():
                return "reload"
    return "stop"


def _snapshot_devices(slots: dict[str, DeviceSlot]) -> list[DeviceSettings]:
    """슬롯의 최신 device 스냅샷 목록."""
    out: list[DeviceSettings] = []
    for slot in slots.values():
        with slot.lock:
            out.append(slot.device.model_copy(deep=True))
    return out


def _persist_slots(
    slots: dict[str, DeviceSlot], *, override: DeviceSettings | None = None
) -> None:
    """런타임 devices[]를 plc_setting.json에 저장한다."""
    devices = _snapshot_devices(slots)
    if override is not None:
        devices = [
            override if d.device_key == override.device_key else d
            for d in devices
        ]
    save_devices(devices)


def _ack_status(code: ClientErrorCode) -> MsgAckStatusEnum:
    """요청 결함은 rejected, 처리 중 실패는 error로 구분한다."""
    if code.is_ok:
        return MsgAckStatusEnum.OK
    if code.category is ClientErrorCategory.REQUEST:
        return MsgAckStatusEnum.REJECTED
    return MsgAckStatusEnum.ERROR


def _emit_cmd_ack(
    cfg: Settings,
    *,
    gateway_address: str,
    ref_msg_id: UUID,
    device_key: str,
    action: MsgCmdREnum | MsgCmdWEnum,
    code: ClientErrorCode = ClientErrorCode.OK,
    reason: str | None = None,
    results: list[MsgWriteItemDTO] | None = None,
) -> None:
    status = _ack_status(code)
    emit_ack(
        cfg,
        MsgAckDTO(
            ref_msg_id=ref_msg_id,
            device_key=device_key,
            action=action,
            status=status,
            code=code,
            reason=reason or (None if code.is_ok else code.label),
            applied_ms=now_ms() if status is MsgAckStatusEnum.OK else None,
            results=results,
        ),
        gateway_address=gateway_address,
    )


def _commit_device(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    slot: DeviceSlot,
    header: ProtocolHeaderDTO,
    body: MsgCmdRDTO,
    new_device: DeviceSettings,
    *,
    reload_client: bool,
) -> None:
    """검증된 DeviceSettings를 저장 → 슬롯 반영 후 ACK를 낸다."""
    if new_device.device_key != body.device_key:
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CMD_DEVICE_MISMATCH,
            reason=f"device_setup.device_key={new_device.device_key}",
        )
        return

    # 저장이 실패하면 런타임도 바꾸지 않는다 (파일·메모리 불일치 방지)
    try:
        _persist_slots(slots, override=new_device)
    except Exception as e:
        err = _as_client_error(e)
        logger.error(
            "[%s] %s persist failed: %s",
            body.device_key,
            body.action.value,
            err.detail or err,
        )
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CONFIG_SAVE_FAILED,
            reason=err.code.value,
        )
        return

    with slot.lock:
        slot.device = new_device
        if reload_client:
            slot.reload.set()

    logger.info(
        "[%s] %s applied scan=%s addrs=%s period_ms=%s reload=%s",
        body.device_key,
        body.action.value,
        [p.model_dump(mode="json") for p in getattr(new_device, "scan", [])],
        new_device.scan_addresses,
        new_device.scan_period_ms,
        reload_client,
    )
    _emit_cmd_ack(
        cfg,
        gateway_address=header.gateway_address,
        ref_msg_id=header.msg_id,
        device_key=body.device_key,
        action=body.action,
    )


def _apply_set_scan(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    slot: DeviceSlot,
    header: ProtocolHeaderDTO,
    body: MsgCmdRDTO,
) -> None:
    """스캔 주소/주기만 반영한다 (재연결 없음). scan 우선, d_address 병행."""
    if (
        body.scan is None
        and body.d_address is None
        and body.period_ms is None
    ):
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CMD_FIELD_MISSING,
            reason="scan/d_address/period_ms 없음",
        )
        return

    with slot.lock:
        data = slot.device.model_dump(mode="json")
    if body.scan is not None:
        data["scan"] = [p.model_dump(mode="json") for p in body.scan]
    elif body.d_address is not None:
        # 레거시 d_address → scan 승격. scan_addresses 는 쓰지 않음
        # (plc_setting 에 남아 있을 때만 읽기 폴백)
        try:
            points = [legacy_addr_to_scan_point(a) for a in body.d_address]
        except (ValueError, ClientError) as e:
            logger.warning(
                "[%s] %s invalid d_address: %s",
                body.device_key,
                body.action.value,
                e,
            )
            _emit_cmd_ack(
                cfg,
                gateway_address=header.gateway_address,
                ref_msg_id=header.msg_id,
                device_key=body.device_key,
                action=body.action,
                code=ClientErrorCode.INVALID_CONFIG,
                reason=str(e),
            )
            return
        data["scan"] = [p.model_dump(mode="json") for p in points]
    if body.period_ms is not None:
        data["scan_period_ms"] = body.period_ms

    try:
        new_device = _device_adapter.validate_python(data)
    except ValidationError as e:
        logger.warning(
            "[%s] %s invalid device setup: %s",
            body.device_key,
            body.action.value,
            e,
        )
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.INVALID_CONFIG,
        )
        return

    _commit_device(
        cfg, slots, slot, header, body, new_device, reload_client=False
    )


def _apply_set_device(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    slot: DeviceSlot,
    header: ProtocolHeaderDTO,
    body: MsgCmdRDTO,
) -> None:
    """전체 DeviceSettings를 반영하고 close→rebuild를 요청한다."""
    if body.device_setup is None:
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CMD_FIELD_MISSING,
            reason="device_setup 없음",
        )
        return

    _commit_device(
        cfg,
        slots,
        slot,
        header,
        body,
        body.device_setup,
        reload_client=True,
    )


def _emit_body_invalid_ack(cfg: Settings, header: ProtocolHeaderDTO) -> None:
    """본문 파싱 실패 ACK. action조차 못 읽으면 로그만 남긴다."""
    raw_action = (header.msg_body or {}).get("action")
    try:
        action = MsgCmdREnum(raw_action)
    except ValueError:
        logger.warning("cmd_r action 판별 불가, ack 생략: %r", raw_action)
        return
    _emit_cmd_ack(
        cfg,
        gateway_address=header.gateway_address,
        ref_msg_id=header.msg_id,
        device_key=header.collector_address,
        action=action,
        code=ClientErrorCode.CMD_BODY_INVALID,
    )


def _handle_cmd_r(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    header: ProtocolHeaderDTO,
) -> None:
    """cmd_r 공통 검증 후 SET_SCAN / SET_DEVICE만 처리한다."""
    try:
        body = MsgCmdRDTO.model_validate(header.msg_body)
    except ValidationError as e:
        logger.warning("cmd_r body invalid: %s", e)
        _emit_body_invalid_ack(cfg, header)
        return

    if body.device_key != header.collector_address:
        logger.warning(
            "cmd_r device_key 불일치: topic=%s body=%s",
            header.collector_address,
            body.device_key,
        )
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=header.collector_address,
            action=body.action,
            code=ClientErrorCode.CMD_DEVICE_MISMATCH,
            reason=f"body.device_key={body.device_key}",
        )
        return

    slot = slots.get(body.device_key)
    if slot is None:
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CMD_UNKNOWN_DEVICE,
        )
        return

    if body.action is MsgCmdREnum.SET_SCAN:
        _apply_set_scan(cfg, slots, slot, header, body)
        return
    if body.action is MsgCmdREnum.SET_DEVICE:
        _apply_set_device(cfg, slots, slot, header, body)
        return

    logger.info(
        "[%s] cmd_r action not implemented: %s",
        body.device_key,
        body.action.value,
    )
    _emit_cmd_ack(
        cfg,
        gateway_address=header.gateway_address,
        ref_msg_id=header.msg_id,
        device_key=body.device_key,
        action=body.action,
        code=ClientErrorCode.CMD_UNSUPPORTED_ACTION,
    )


def _emit_cmd_w_body_invalid_ack(cfg: Settings, header: ProtocolHeaderDTO) -> None:
    """cmd_w 본문 파싱 실패 ACK. action조차 못 읽으면 로그만 남긴다."""
    raw_action = (header.msg_body or {}).get("action")
    try:
        action = MsgCmdWEnum(raw_action)
    except ValueError:
        logger.warning("cmd_w action 판별 불가, ack 생략: %r", raw_action)
        return
    _emit_cmd_ack(
        cfg,
        gateway_address=header.gateway_address,
        ref_msg_id=header.msg_id,
        device_key=header.collector_address,
        action=action,
        code=ClientErrorCode.CMD_BODY_INVALID,
    )


def _check_write_item(
    device: DeviceSettings, item: MsgWriteItemDTO
) -> ClientError | None:
    """쓰기 항목 한 건의 요청 단계 검증. 통과하면 None.

    1워드 쓰기만 허용한다: 단일 워드 주소, 비트·구간 표기 불가, 값은 16bit 범위.
    """
    try:
        span = parse_addr_span(item.addr)
    except ClientError as e:
        return e
    if span.end != span.start or span.bit is not None:
        return ClientError(
            ClientErrorCode.UNSUPPORTED_ADDR,
            f"단일 워드 주소만 쓸 수 있음 (비트·구간 불가): {item.addr}",
        )
    if not -0x8000 <= item.value <= 0xFFFF:
        return ClientError(
            ClientErrorCode.CMD_BODY_INVALID,
            f"값이 16bit 범위 밖(-32768~65535): {item.value}",
        )
    if not addr_in_ranges(item.addr, device.write_allow):
        return ClientError(
            ClientErrorCode.CMD_ADDR_NOT_ALLOWED,
            f"write_allow 밖의 주소: {item.addr}",
        )
    return None


def _handle_cmd_w(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    header: ProtocolHeaderDTO,
) -> None:
    """cmd_w 를 검증하고 통과하면 워커 큐에 넣는다. 실제 PLC 쓰기와 ACK 는 워커가 낸다."""
    received = time.monotonic()
    try:
        body = MsgCmdWDTO.model_validate(header.msg_body)
    except ValidationError as e:
        logger.warning("cmd_w body invalid: %s", e)
        _emit_cmd_w_body_invalid_ack(cfg, header)
        return

    def reject(
        code: ClientErrorCode,
        reason: str | None = None,
        results: list[MsgWriteItemDTO] | None = None,
    ) -> None:
        logger.warning(
            "[%s] cmd_w rejected msg_id=%s %s(%s) %s",
            body.device_key,
            header.msg_id,
            code.value,
            code.label,
            reason or "",
        )
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=code,
            reason=reason,
            results=results,
        )

    if body.device_key != header.collector_address:
        reject(
            ClientErrorCode.CMD_DEVICE_MISMATCH,
            f"body.device_key={body.device_key}",
        )
        return

    slot = slots.get(body.device_key)
    if slot is None:
        reject(ClientErrorCode.CMD_UNKNOWN_DEVICE)
        return

    if body.action is not MsgCmdWEnum.CONTROL_COMMAND:
        reject(ClientErrorCode.CMD_UNSUPPORTED_ACTION)
        return

    if not body.command:
        reject(ClientErrorCode.CMD_FIELD_MISSING, "command 비어 있음")
        return
    if len(body.command) > WRITE_MAX_ITEMS:
        reject(
            ClientErrorCode.CMD_BODY_INVALID,
            f"command 는 최대 {WRITE_MAX_ITEMS}건",
        )
        return
    if body.timeout_ms <= 0:
        reject(ClientErrorCode.CMD_BODY_INVALID, "timeout_ms 는 양수")
        return

    with slot.lock:
        device = slot.device.model_copy(deep=True)

    if device.mode == "xgt":
        reject(ClientErrorCode.UNSUPPORTED_ADDR, "xgt 모드는 쓰기 미지원")
        return

    # 항목별 검증. 하나라도 어긋나면 전체를 거부하고 어느 항목인지 results 에 싣는다.
    checked: list[MsgWriteItemDTO] = []
    first_err: ClientError | None = None
    for item in body.command:
        err = _check_write_item(device, item)
        if err is not None and first_err is None:
            first_err = err
        checked.append(
            MsgWriteItemDTO(
                addr=item.addr,
                value=item.value,
                error=err.code.value if err is not None else None,
            )
        )
    if first_err is not None:
        reject(first_err.code, first_err.detail or None, results=checked)
        return

    if not slot.connected.is_set():
        # PLC 연결이 없으면 큐에 쌓지 않고 바로 실패로 알린다 (뒤늦게 실행되는 쓰기 방지)
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.CONNECT_FAILED,
            reason="PLC 미연결",
            results=[
                MsgWriteItemDTO(
                    addr=i.addr, value=i.value, error=ClientErrorCode.CONNECT_FAILED.value
                )
                for i in body.command
            ],
        )
        return

    pending = PendingWrite(
        msg_id=header.msg_id,
        gateway_address=header.gateway_address,
        device_key=body.device_key,
        action=body.action,
        items=[MsgWriteItemDTO(addr=i.addr, value=i.value) for i in body.command],
        deadline=received + body.timeout_ms / 1000.0,
    )
    try:
        slot.write_queue.put_nowait(pending)
    except queue.Full:
        _emit_cmd_ack(
            cfg,
            gateway_address=header.gateway_address,
            ref_msg_id=header.msg_id,
            device_key=body.device_key,
            action=body.action,
            code=ClientErrorCode.TIMEOUT,
            reason="cmd_w 큐 가득",
        )
        return
    slot.write_event.set()


def _remember_write_ack(slot: DeviceSlot, msg_id: UUID, ack: MsgAckDTO) -> None:
    """워커 전용: 최근 ACK 를 기억한다 (오래된 것부터 버림)."""
    slot.recent_write_acks[msg_id] = ack
    while len(slot.recent_write_acks) > WRITE_DEDUPE_MAX:
        slot.recent_write_acks.popitem(last=False)


def _ack_pending_write(
    cfg: Settings,
    slot: DeviceSlot,
    cmd: PendingWrite,
    ack: MsgAckDTO,
) -> None:
    """워커 전용: cmd_w 결과 ACK 를 발행하고 중복 방지용으로 기억한다."""
    _remember_write_ack(slot, cmd.msg_id, ack)
    emit_ack(cfg, ack, gateway_address=cmd.gateway_address)


def _failed_write_ack(
    cmd: PendingWrite, code: ClientErrorCode, reason: str
) -> MsgAckDTO:
    """실행하지 않은 cmd_w 의 실패 ACK."""
    return MsgAckDTO(
        ref_msg_id=cmd.msg_id,
        device_key=cmd.device_key,
        action=cmd.action,
        status=_ack_status(code),
        code=code,
        reason=reason,
        applied_ms=None,
        results=[
            MsgWriteItemDTO(addr=i.addr, value=i.value, error=code.value)
            for i in cmd.items
        ],
    )


def _fail_pending_writes(
    cfg: Settings, slot: DeviceSlot, code: ClientErrorCode, reason: str
) -> None:
    """큐에 남은 cmd_w 를 실행하지 않고 전부 실패 ACK 로 비운다."""
    slot.write_event.clear()
    while True:
        try:
            cmd = slot.write_queue.get_nowait()
        except queue.Empty:
            return
        _ack_pending_write(cfg, slot, cmd, _failed_write_ack(cmd, code, reason))


def _process_write_commands(
    cfg: Settings, slot: DeviceSlot, client: BaseClient
) -> ClientError | None:
    """워커 스레드: 대기 중인 cmd_w 를 PLC 에 쓰고 ACK 를 낸다.

    연결 오류가 나면 그 오류를 돌려준다 (호출측이 재연결). 남은 큐는 실패 ACK 로 비운다.
    """
    # 비우기 전에 먼저 clear: 그 사이 들어온 건 아래 루프가 가져가거나 다음 wake 로 이어진다.
    slot.write_event.clear()
    while True:
        try:
            cmd = slot.write_queue.get_nowait()
        except queue.Empty:
            return None

        cached = slot.recent_write_acks.get(cmd.msg_id)
        if cached is not None:
            logger.info(
                "[%s] cmd_w duplicate msg_id=%s → ack 재발행",
                cmd.device_key,
                cmd.msg_id,
            )
            emit_ack(cfg, cached, gateway_address=cmd.gateway_address)
            continue

        if time.monotonic() > cmd.deadline:
            logger.warning(
                "[%s] cmd_w expired msg_id=%s (실행 안 함)",
                cmd.device_key,
                cmd.msg_id,
            )
            _ack_pending_write(
                cfg,
                slot,
                cmd,
                _failed_write_ack(
                    cmd,
                    ClientErrorCode.CMD_EXPIRED,
                    ClientErrorCode.CMD_EXPIRED.label,
                ),
            )
            continue

        try:
            results = write_items(client, cmd.items)
        except ClientError as e:
            logger.error(
                "[%s] cmd_w write failed (reconnect) msg_id=%s: %s(%s) %s",
                cmd.device_key,
                cmd.msg_id,
                e.code.value,
                e.code.label,
                e.detail or e,
            )
            # 쓰기가 PLC 에 반영됐는지 알 수 없다. 성공으로 보고하지 않는다.
            _ack_pending_write(
                cfg,
                slot,
                cmd,
                _failed_write_ack(cmd, e.code, e.detail or e.code.label),
            )
            _fail_pending_writes(
                cfg,
                slot,
                ClientErrorCode.CONNECT_FAILED,
                "PLC 연결 오류로 취소",
            )
            return e

        ack = build_write_ack(
            ref_msg_id=cmd.msg_id,
            device_key=cmd.device_key,
            action=cmd.action,
            results=results,
        )
        logger.info(
            "[%s] cmd_w msg_id=%s gateway=%s %s → %s",
            cmd.device_key,
            cmd.msg_id,
            cmd.gateway_address,
            [(r.addr, r.value, r.error) for r in results],
            ack.status.value,
        )
        _ack_pending_write(cfg, slot, cmd, ack)


def _dispatch_sub(
    cfg: Settings,
    slots: dict[str, DeviceSlot],
    header: ProtocolHeaderDTO,
) -> None:
    """SUB로 받은 헤더를 로그하고, 구현된 타입만 처리한다."""
    # DATA/HEALTH/ACK PUB와 동일하게 전문을 INFO로 남긴다 (수신 경로)
    logger.info(
        "[SUB %s] %s",
        header.msg_type.value.upper(),
        header.model_dump_json(),
    )

    if header.msg_type is MsgTypeEnum.CMD_R:
        _handle_cmd_r(cfg, slots, header)
        return
    if header.msg_type is MsgTypeEnum.CMD_W:
        _handle_cmd_w(cfg, slots, header)
        return
    if header.msg_type in (MsgTypeEnum.ACK, MsgTypeEnum.HEALTH):
        # collector는 보통 PUB만 하지만, SUB로 들어오면 로그만
        return
    logger.debug("sub ignore msg_type=%s", header.msg_type.value)


def _rebuild_client(slot: DeviceSlot, client: BaseClient) -> tuple[DeviceSettings, BaseClient]:
    """SET_DEVICE 반영: 기존 연결을 닫고 slot.device로 클라이언트를 다시 만든다."""
    with slot.lock:
        device = slot.device.model_copy(deep=True)
        slot.reload.clear()
    logger.info(
        "[%s] reloading client settings target=%s",
        device.device_key,
        getattr(device, "port", None) or getattr(device, "host", None),
    )
    _safe_close(client)
    return device, build_client(device)


def run_device(cfg: Settings, slot: DeviceSlot) -> None:
    """단일 디바이스의 연결·스캔·재연결·설정 리로드 루프를 돌린다."""
    reconnect_s = cfg.app.reconnect_period_ms / 1000.0
    with slot.lock:
        device = slot.device.model_copy(deep=True)
    client = build_client(device)

    logger.info(
        "[%s] worker start mode=%s target=%s scan=%s addrs=%s period_ms=%s",
        device.device_key,
        device.mode,
        client._target(),
        [p.model_dump(mode="json") for p in device_scan_points(device)],
        device.scan_addresses,
        device.scan_period_ms,
    )

    try:
        while _running:
            # 연결 실패 재시도 중에도 SET_DEVICE가 오면 여기서 client를 교체한다.
            # (예전에는 ensure_connected가 무한 재시도하며 reload를 무시해
            #  파일만 ttyUSB0으로 바뀌고 런타임은 COM3에 남는 버그가 있었다.)
            if slot.reload.is_set():
                device, client = _rebuild_client(slot, client)
                continue

            with slot.lock:
                device = slot.device.model_copy(deep=True)

            status = ensure_connected(
                cfg, device, client, reconnect_s, wake=slot.reload
            )
            if status == "stop":
                break
            if status == "reload":
                device, client = _rebuild_client(slot, client)
                continue

            slot.connected.set()
            while _running:
                if slot.reload.is_set():
                    device, client = _rebuild_client(slot, client)
                    break

                # cmd_w: 스캔 사이에 같은 스레드·같은 연결로 쓴다 (PLC 세션 동시 접근 방지)
                write_err = _process_write_commands(cfg, slot, client)
                if write_err is not None:
                    _emit_device_health(
                        cfg,
                        device.device_key,
                        device_ok=False,
                        reason=write_err.code.value,
                    )
                    _safe_close(client)
                    break

                with slot.lock:
                    device = slot.device.model_copy(deep=True)
                period_s = device.scan_period_ms / 1000.0

                started = time.monotonic()
                try:
                    data = scan_once(device, client)
                    emit_data(cfg, data)
                except Exception as e:
                    # 연결성 등 스캔 단위 실패만 HEALTH. 번지 soft-fail은 DATA에 포함.
                    err = _as_client_error(e)
                    logger.warning(
                        "[%s] scan failed: %s(%s) %s",
                        device.device_key,
                        err.code.value,
                        err.code.label,
                        err.detail or err,
                    )
                    if err.code.requires_reconnect:
                        _emit_device_health(
                            cfg,
                            device.device_key,
                            device_ok=False,
                            reason=err.code.value,
                        )
                        logger.warning(
                            "[%s] reconnecting due to %s",
                            device.device_key,
                            err.code.label,
                        )
                        _safe_close(client)
                        break
                    logger.error(
                        "[%s] unexpected scan error (no reconnect): %s",
                        device.device_key,
                        err.detail or err,
                    )

                elapsed = time.monotonic() - started
                remain = period_s - elapsed
                if remain > 0 and _running:
                    _sleep_interruptible(
                        remain, wake=slot.reload, also=slot.write_event
                    )

            # 연결 루프를 벗어남(재연결/리로드/종료): 남은 cmd_w 는 실행하지 않고 실패 처리
            slot.connected.clear()
            _fail_pending_writes(
                cfg,
                slot,
                ClientErrorCode.CONNECT_FAILED,
                "PLC 연결 종료로 취소",
            )
    finally:
        _safe_close(client)
        logger.info("[%s] worker stop", device.device_key)


def run(cfg: Settings | None = None) -> None:
    """ZeroMQ를 열고 디바이스 워커·SUB 디스패치를 돌린다."""
    global _running, _zmq
    cfg = cfg or settings
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    slots = {d.device_key: DeviceSlot(device=d) for d in cfg.devices}

    logger.info(
        "daemon start devices=%s reconnect_ms=%s",
        list(slots.keys()),
        cfg.app.reconnect_period_ms,
    )

    zmq = ZeroMqClient(
        cfg.app.zmq,
        device_ids=list(slots.keys()),
    )
    try:
        zmq.connect()
    except Exception as e:
        err = _as_client_error(e)
        logger.error(
            "ZeroMQ connect failed: %s(%s) %s",
            err.code.value,
            err.code.label,
            err.detail or err,
        )
        raise
    _zmq = zmq

    threads = [
        threading.Thread(
            target=run_device,
            args=(cfg, slot),
            name=f"plc-{device_id}",
            daemon=True,
        )
        for device_id, slot in slots.items()
    ]
    for t in threads:
        t.start()

    try:
        while _running:
            try:
                header = zmq.recv()
            except Exception as e:
                err = _as_client_error(e)
                logger.warning(
                    "zmq sub failed: %s(%s) %s",
                    err.code.value,
                    err.code.label,
                    err.detail or err,
                )
                _sleep_interruptible(0.2)
                continue
            if header is None:
                continue
            try:
                _dispatch_sub(cfg, slots, header)
            except Exception as e:
                err = _as_client_error(e)
                logger.error(
                    "cmd dispatch failed: %s(%s) %s",
                    err.code.value,
                    err.code.label,
                    err.detail or err,
                )
    finally:
        _running = False
        for t in threads:
            t.join(timeout=cfg.app.reconnect_period_ms / 1000.0 + 2.0)
        _zmq = None
        try:
            zmq.close()
        except Exception as e:
            logger.debug("zmq close failed: %s", e)
        logger.info("daemon stop")


if __name__ == "__main__":
    run()
