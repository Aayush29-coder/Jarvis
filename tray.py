"""Compatibility entry-point delegating to jarvis.desktop.tray."""

from jarvis.desktop.tray import JarvisTrayApp, main

__all__ = ["JarvisTrayApp", "main"]

if __name__ == "__main__":
    main()
