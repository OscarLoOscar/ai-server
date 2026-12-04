import sys

from app.rag.engine import ingest
from app.rag.samples import ensure_samples


def main() -> int:
    ensure_samples()
    result = ingest(force="--force" in sys.argv[1:])
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
