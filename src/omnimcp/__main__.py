import sys


def main():
    if sys.argv[1:] == ["doctor", "--quick"]:
        from omnimcp.health import quick_checks, report

        sys.exit(report(quick_checks()))
    from omnimcp.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
