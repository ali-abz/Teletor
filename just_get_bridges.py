"""Send bridge requests without fetching mail or publishing."""
from run import send_all


if __name__ == '__main__':
    raise SystemExit(0 if send_all() else 1)
