"""Production entry point for the local customer-service application."""

from __future__ import annotations

from waitress import serve

from app_factory import build_default_app
from settings import Settings


def main() -> None:
    settings = Settings.from_env().validate()
    app = build_default_app(settings)
    serve(app, host=settings.app_host, port=settings.app_port, threads=8)


if __name__ == "__main__":
    main()
