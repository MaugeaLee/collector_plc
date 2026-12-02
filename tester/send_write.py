"""
collector에 cmd_w(CONTROL_COMMAND, 1워드 쓰기)를 보내는 스모크 테스트.

이 스크립트가 게이트웨이(미들웨어) 역할을 한다. .env 의 bind/connect 방향을 따른다.
  - collector SUB 가 connect(ZMQ_SUB_BIND=false) → 이 스크립트 PUB 가 ZMQ_SUB_ENDPOINT 에 bind
  - collector PUB 가 connect(ZMQ_PUB_BIND=false) → 이 스크립트 SUB 가 ZMQ_PUB_ENDPOINT 에 bind
  (true 면 반대로 이 스크립트가 connect)
따라서 미들웨어와 동시에 띄우면 포트가 겹친다. 둘 중 하나만 쓴다.

사용 (프로젝트 루트, collector 실행 중):
    python tester/send_write.py plc-modbus-tcp-1 D2200 1
    python tester/send_write.py plc-modbus-tcp-1 D2200 0 --timeout-ms 2000

주의: plc_setting.json 해당 디바이스의 write_allow 에 주소가 들어 있어야 한다.
      같은 msg_id 로 ACK 가 올 때까지 주기적으로 재전송한다(collector 가 중복은 한 번만 쓴다).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

import zmq
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

PUB_ENDPOINT = os.getenv("ZMQ_PUB_ENDPOINT", "tcp://127.0.0.1:5556").strip()
SUB_ENDPOINT = os.getenv("ZMQ_SUB_ENDPOINT", "tcp://127.0.0.1:5555").strip()
COLLECTOR_PUB_BIND = os.getenv("ZMQ_PUB_BIND", "true").strip().lower() in ("1", "true", "yes")
COLLECTOR_SUB_BIND = os.getenv("ZMQ_SUB_BIND", "false").strip().lower() in ("1", "true", "yes")
GATEWAY_ADDRESS = os.getenv("GATEWAY_ADDRESS", "gateway").strip()

CMD_TOPIC = "middleware.gateway.cmd_w"
DEFAULT_JOIN_S = 1.5
DEFAULT_RESEND_S = 0.5


def _now_ms() -> int:
    return int(time.time() * 1000)


def main() -> int:
    p = argparse.ArgumentParser(description="collector cmd_w(1워드 쓰기) 테스트")
    p.add_argument("device_key")
    p.add_argument("addr", help="예: D2200 (단일 워드)")
    p.add_argument("value", type=int, help="-32768 ~ 65535")
    p.add_argument("--timeout-ms", type=int, default=3000)
    p.add_argument("--wait", type=float, default=10.0, help="ACK 대기 초")
    p.add_argument("--join", type=float, default=DEFAULT_JOIN_S, help="접속 대기 초")
    p.add_argument("--resend", type=float, default=DEFAULT_RESEND_S, help="재전송 간격 초")
    args = p.parse_args()

    msg_id = str(uuid4())
    header = {
        "msg_id": msg_id,
        "gateway_address": GATEWAY_ADDRESS,
        "collector_address": args.device_key,
        "msg_type": "cmd_w",
        "msg_body": {
            "device_key": args.device_key,
            "action": "CONTROL_COMMAND",
            "command": [{"addr": args.addr, "value": args.value}],
            "timeout_ms": args.timeout_ms,
        },
        "timestamp_ms": _now_ms(),
    }
    payload = json.dumps(header, ensure_ascii=False).encode("utf-8")

    ctx = zmq.Context.instance()
    pub = ctx.socket(zmq.PUB)
    pub.setsockopt(zmq.LINGER, 0)
    # collector 가 connect 하면 이쪽이 bind, collector 가 bind 하면 이쪽이 connect
    (pub.connect if COLLECTOR_SUB_BIND else pub.bind)(SUB_ENDPOINT)

    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.LINGER, 0)
    sub.setsockopt(zmq.RCVTIMEO, 200)
    sub.setsockopt_string(zmq.SUBSCRIBE, f"collector.plc.{args.device_key}.ack")
    (sub.connect if COLLECTOR_PUB_BIND else sub.bind)(PUB_ENDPOINT)

    print(f"msg_id={msg_id}")
    print(f"PUB {SUB_ENDPOINT} topic={CMD_TOPIC}  /  SUB {PUB_ENDPOINT}")
    time.sleep(max(0.0, args.join))

    deadline = time.monotonic() + max(1.0, args.wait)
    next_send = 0.0
    sent = 0
    try:
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_send:
                pub.send_multipart([CMD_TOPIC.encode(), payload])
                sent += 1
                next_send = now + max(0.1, args.resend)
                print(f"... sent #{sent} (waiting ack)")
            try:
                frames = sub.recv_multipart()
            except zmq.Again:
                continue
            if len(frames) < 2:
                continue
            try:
                ack = json.loads(frames[-1])
            except json.JSONDecodeError:
                continue
            body = ack.get("msg_body") or {}
            if str(body.get("ref_msg_id")) != msg_id:
                continue
            print("\nack:")
            print(json.dumps(ack, ensure_ascii=False, indent=2))
            return 0 if body.get("status") == "ok" else 1
    finally:
        pub.close(linger=0)
        sub.close(linger=0)
    print(f"\n(no ack within {args.wait}s, sent={sent})")
    return 2


if __name__ == "__main__":
    sys.exit(main())
