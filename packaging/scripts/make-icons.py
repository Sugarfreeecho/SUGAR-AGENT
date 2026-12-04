"""生成桌面版图标资源。

Windows：assets/app.ico（多尺寸）与 assets/tray.ico
macOS：  assets/app.icns 与 assets/trayTemplate.png（16/32 单色模板图）
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
PACKAGING = HERE.parent
REPO = PACKAGING.parent
ASSETS = PACKAGING / "assets"
LOGO = REPO / "app" / "assets" / "sugar-logo.png"
TRAY = REPO / "app" / "assets" / "sugar_tray.ico"


def main() -> int:
    ASSETS.mkdir(parents=True, exist_ok=True)
    if not LOGO.is_file():
        print(f"缺少图标源文件：{LOGO}", file=sys.stderr)
        return 1

    image = Image.open(LOGO).convert("RGBA")
    # The repository's .png source currently contains WebP bytes. Native GDI+
    # needs an actual PNG; re-encoding also makes the packaged asset unambiguous.
    image.save(PACKAGING / "electron" / "sugar-logo.png", format="PNG")
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    target = ASSETS / "app.ico"
    image.save(target, format="ICO", sizes=sizes)
    print(f"已生成应用图标：{target}（{image.width}x{image.height} → {len(sizes)} 个尺寸）")

    if TRAY.is_file():
        shutil.copyfile(TRAY, ASSETS / "tray.ico")
        print(f"已复制托盘图标：{ASSETS / 'tray.ico'}")
    else:
        image.resize((32, 32), Image.LANCZOS).save(ASSETS / "tray.ico", format="ICO", sizes=[(32, 32), (16, 16)])
        print(f"已生成托盘图标（回退）：{ASSETS / 'tray.ico'}")

    make_macos(image)
    return 0


def make_macos(image: "Image.Image") -> None:
    """macOS 资源：应用图标 .icns + 菜单栏模板图。

    electron-builder 的 mac 目标要求图标至少 512×512，仓库源图是 256×256，
    这里用 LANCZOS 放大到 1024 再写 ICNS（Retina 下略软，但可正常打包）。
    菜单栏图标必须是「黑色 + alpha」的模板图，系统会自动适配深浅色。
    """
    upscaled = image.resize((1024, 1024), Image.LANCZOS)
    icns = ASSETS / "app.icns"
    upscaled.save(icns, format="ICNS")
    print(f"已生成 macOS 应用图标：{icns}（1024x1024，含多档尺寸）")

    silhouette = Image.new("RGBA", image.size, (0, 0, 0, 0))
    silhouette.putalpha(image.getchannel("A"))
    silhouette.resize((16, 16), Image.LANCZOS).save(ASSETS / "trayTemplate.png", format="PNG")
    silhouette.resize((32, 32), Image.LANCZOS).save(ASSETS / "trayTemplate@2x.png", format="PNG")
    print(f"已生成 macOS 菜单栏模板图：{ASSETS / 'trayTemplate.png'}（+ @2x）")


if __name__ == "__main__":
    raise SystemExit(main())
