# 쓰기 스모크 테스트 (D2150 / D2151)

`collector_plc`에 `cmd_w`(CONTROL_COMMAND, 1워드 쓰기)를 보내 PLC 특정 주소에 값이 써지는지 확인하는 절차를 정리한다.
`tester/send_write.py`가 게이트웨이(미들웨어) 역할을 하며 ACK가 올 때까지 재전송한다.

## 대상 주소

| 항목 | 값 |
|------|-----|
| device_key | `plc-modbus-tcp-1` (`modbus_tcp`, 192.168.1.30:502, device_id 1) |
| 주소 | `D2150`, `D2151` |
| 값 범위 | `0` ~ `1` (`middleware_edge_forwarder/command_map.json`의 `min`/`max`) |
| 허용 목록 | `plc_setting.json` → `write_allow: ["D2150~D2151"]` |

`command_map.json` 매핑 (미들웨어가 MQTT 토픽을 받아 위 주소로 쓴다):

| 명령 id | 주소 | 토픽 |
|---------|------|------|
| `wingwing-server-signal-001` | `D2150` | `.../HumanDetectionData/HumanState_TEST` |
| `wingwing-server-signal-002` | `D2151` | `.../Doosan_M1509/RobotOperationalState/DischargeComplated` |

## 사전 조건

1. `plc_setting.json`의 해당 디바이스에 `write_allow`가 들어 있어야 한다. 비어 있으면 모든 쓰기가 `E-4106`으로 거부된다.
2. collector가 실행 중이고 PLC에 연결되어 있어야 한다. 미연결이면 즉시 `E-1001`이다.
3. **미들웨어(`middleware-edge-forwarder`)와 `send_write.py`는 같은 ZeroMQ 포트를 쓴다.** 동시에 띄우면 포트가 겹치므로 테스트 동안 미들웨어를 멈춘다.

```bash
sudo systemctl stop middleware-edge-forwarder.service   # 테스트 전
# ... 스모크 테스트 ...
sudo systemctl start middleware-edge-forwarder.service  # 테스트 후
```

실행은 `collector_plc` 프로젝트 루트에서 한다 (가상환경 활성화 상태).

```bash
cd collector_plc
source .venv/bin/activate
```

## 1. 단건 쓰기

```bash
python tester/send_write.py plc-modbus-tcp-1 D2150 1
python tester/send_write.py plc-modbus-tcp-1 D2150 0
python tester/send_write.py plc-modbus-tcp-1 D2151 1
python tester/send_write.py plc-modbus-tcp-1 D2151 0
```

옵션: `--timeout-ms 2000`(기본 3000), `--wait 10`(ACK 대기 초), `--join 1.5`(접속 대기 초), `--resend 0.5`(재전송 간격 초)

종료 코드: `0` = ACK ok, `1` = ACK가 ok가 아님, `2` = ACK 없음.

성공 ACK 예:

```json
{
  "msg_type": "ack",
  "msg_body": {
    "ref_msg_id": "<보낸 msg_id>",
    "status": "ok",
    "code": "S-0000",
    "results": [{"addr": "D2150", "error": null}]
  }
}
```

## 2. 일괄 스모크 스크립트 (1 → 0 순차 쓰기)

두 주소에 1을 쓰고 0으로 되돌리면서, 하나라도 실패하면 즉시 중단한다.

```bash
#!/usr/bin/env bash
set -euo pipefail

DEVICE="${1:-plc-modbus-tcp-1}"
ADDRS=(D2150 D2151)

for addr in "${ADDRS[@]}"; do
  for val in 1 0; do
    echo "=== ${DEVICE} ${addr} <- ${val}"
    python tester/send_write.py "$DEVICE" "$addr" "$val" --timeout-ms 3000 --wait 10
    sleep 0.5
  done
done

echo "SMOKE OK"
```

사용:

```bash
bash smoke_write.sh                    # 기본 plc-modbus-tcp-1
bash smoke_write.sh plc-modbus-rtu-1   # RTU 디바이스 (아래 참고)
```

## 3. 값 반영 확인

쓰기 후 collector는 `scan`에 등록된 주소만 DATA로 발행한다. `D2150`/`D2151`은 현재 `scan` 목록에 없으므로 ACK `ok`가 성공 판정 기준이다.
값을 직접 읽어 확인하려면 `scan`에 아래 두 항목을 추가한다.

```json
{"addr": "D2150", "type": "word", "name": "HumanState 신호"},
{"addr": "D2151", "type": "word", "name": "배출 완료 신호"}
```

collector 로그로 쓰기 동작을 볼 수 있다.

```bash
sudo journalctl -u collector-plc.service -f
```

## 4. Modbus RTU 디바이스로 테스트할 때

`modbus_rtu` 디바이스도 같은 경로(`write_register`, function code 06)로 쓴다. 달라지는 것은 아래 두 가지다.

1. `plc_setting.json`의 RTU 디바이스(예: `plc-modbus-rtu-1`)에 `write_allow`를 추가한다.
   ```json
   "write_allow": ["D2150~D2151"]
   ```
2. `send_write.py`에는 그 RTU 디바이스의 `device_key`를 넘긴다.
   ```bash
   python tester/send_write.py plc-modbus-rtu-1 D2150 1
   ```

시리얼 포트(`/dev/ttyUSB*` 등) 접근 권한이 있어야 한다 (`dialout` 그룹 또는 systemd 서비스 설정).

## 실패 코드

| 코드 | 의미 | 조치 |
|------|------|------|
| `E-4106` | `write_allow` 밖의 주소 | `plc_setting.json`의 `write_allow` 확인 |
| `E-4107` | `timeout_ms` 초과로 폐기 | PLC 응답 지연 확인, `--timeout-ms` 증가 |
| `E-4101` | 값이 16bit 범위 밖 | 값을 -32768 ~ 65535로 조정 |
| `E-4001` | 비트(`D2150.5`)나 구간(`D2150~2151`) 지정 등 미지원 주소 | 단일 워드 주소 사용 |
| `E-1001` | PLC 미연결 | PLC 연결(IP, 포트, 시리얼) 확인 |
| (ACK 없음, 종료 코드 2) | collector 미실행 또는 포트 충돌 | collector 상태와 미들웨어 중지 여부 확인 |

## 참고

- 같은 `msg_id`는 collector가 한 번만 쓴다. 재전송은 안전하다.
- `command_map.json`의 `min`/`max` 범위(0~1)는 미들웨어 쪽 검증이다. `send_write.py`는 이 범위를 검사하지 않으므로 직접 테스트할 때 범위를 지켜야 한다.
- 쓰기 대상은 실제 설비 신호다. 설비가 가동 중이면 값을 바꾸기 전에 확인한다.
