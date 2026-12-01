"""One short-lived child per PDF. The deployment container also limits memory and CPU."""
import json
import sys


def main():
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    from .ingestion import DocumentError, parse_document
    from .pdf_parser import MAX_BYTES, MAX_CHARS

    try:
        result = {"pages": parse_document("document.pdf", sys.stdin.buffer.read(MAX_BYTES + 1), MAX_CHARS)}
    except DocumentError as error:
        result = {"error": str(error)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
