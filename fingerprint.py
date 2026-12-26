from __future__ import annotations

WIN_FONTS = ["Arial", "Calibri", "Cambria", "Consolas", "Courier New",
             "Georgia", "Segoe UI", "Tahoma", "Times New Roman",
             "Trebuchet MS", "Verdana"]
MAC_FONTS = ["Helvetica", "Helvetica Neue", "SF Pro", "Arial", "Avenir",
             "Menlo", "Monaco", "Times", "Geneva", "Lucida Grande", "Verdana"]

DEVICE_CLASSES = [
    ("Windows", "1366x768", "4", "4", "Google Inc. (Intel)",
     "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Windows", "1920x1080", "6", "8", "Google Inc. (Intel)",
     "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Windows", "2560x1440", "8", "8", "Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Windows", "1366x768", "4", "8", "Google Inc. (Intel)",
     "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Windows", "1920x1080", "8", "8", "Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Windows", "2560x1440", "8", "8", "Google Inc. (AMD)",
     "ANGLE (AMD, AMD Radeon RX Vega 8 Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("macOS", "1440x900", "8", "8", "Google Inc. (Apple)",
     "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"),
    ("macOS", "1512x982", "8", "8", "Google Inc. (Apple)",
     "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)"),
    ("macOS", "2560x1600", "8", "8", "Google Inc. (Apple)",
     "ANGLE (Apple, ANGLE Metal Renderer: Apple M1 Pro, Unspecified Version)"),
    ("macOS", "1680x1050", "8", "8", "Google Inc. (Apple)",
     "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"),
]


def ua_for(os_name: str, kernel: int | str) -> str:
    if os_name == "Windows":
        return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{kernel}.0.0.0 Safari/537.36")
    return (f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{kernel}.0.0.0 Safari/537.36")


def fingerprint(os_name: str, kernel: int | str, screen: str, vendor: str,
                renderer: str, cores: str, ram: str, tz: str,
                language: list[str] | tuple[str, ...] | None = None) -> dict:
    w, h = screen.split("x")
    langs = list(language or ("en-US", "en"))
    return {
        "automatic_timezone": "0",
        "timezone": tz,
        "location_switch": "1",
        "language_switch": "0",
        "language": langs,
        "page_language_switch": "1",
        "page_language": langs[0],
        "ua": ua_for(os_name, kernel),
        "screen_resolution": f"{w}_{h}",
        "fonts": WIN_FONTS if os_name == "Windows" else MAC_FONTS,
        "canvas": "1",
        "webgl": "2",
        "webgl_config": {"unmasked_vendor": vendor,
                         "unmasked_renderer": renderer,
                         "webgpu": {"webgpu_switch": "0"}},
        "webgl_image": "1",
        "flash": "block",
        "webrtc": "disabled",
        "audio": "1",
        "do_not_track": "default",
        "hardware_concurrency": cores,
        "device_memory": ram,
        "scan_port_type": "1",
        "media_devices": "2",
        "media_devices_num": {"audioinput_num": "1", "videoinput_num": "1",
                              "audiooutput_num": "2"},
        "client_rects": "1",
        "device_name_switch": "1",
        "device_name": "",
        "speech_switch": "1",
        "mac_address_config": {"model": "1"},
        "gpu": "1",
        "browser_kernel_config": {"type": "chrome", "version": str(kernel)},
    }
