"""브리지가 읽는 발행 계획을 파일로 내보낸다.

URL 로 받을 수 없는 환경(망 분리 등)에서 이 파일을 브리지의 PUBLISH_PLAN_FILE 위치로 복사한다.

    python -m scripts.export_publish_plan                 # DATA_ROOT/config/bridge/publish-plan.json
    python -m scripts.export_publish_plan --out plan.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.publish_plan import current_publish_plan, write_publish_plan
from config import settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=settings.storage.site_config_dir / "bridge" / "publish-plan.json")
    args = parser.parse_args()
    try:
        plan = current_publish_plan()
    except LookupError as exc:
        print(f"실패: {exc}", file=sys.stderr)
        return 1
    write_publish_plan(args.out, plan)
    packages = len({point["packageId"] for point in plan["points"]})
    print(f"{args.out}: 패키지 {packages}개, 토픽 {len(plan['points'])}개, hash {plan['hash'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
