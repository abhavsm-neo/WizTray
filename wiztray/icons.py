"""Bulb icon drawn with Pillow, tinted with the bulb's current color."""

from PIL import Image, ImageDraw

OFF_FILL = (150, 150, 150)
DEFAULT_FILL = (255, 214, 120)


def bulb_image(color=None, offline=False, size=64):
    """color: RGB of the light, or None when it's off."""
    s = 256  # draw large and downsample for anti-aliasing
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    fill = tuple(color) if color else OFF_FILL
    outline = (40, 40, 40)
    w = 12

    if color:  # soft glow behind the glass
        glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((20, 0, 236, 216), fill=fill + (70,))
        img.alpha_composite(glow)

    d.polygon([(84, 140), (172, 140), (160, 190), (96, 190)], fill=fill, outline=outline)
    d.ellipse((48, 12, 208, 172), fill=fill, outline=outline, width=w)
    d.rectangle((84, 128, 172, 150), fill=fill)  # hide the seam between glass and neck
    d.line([(84, 140), (96, 190)], fill=outline, width=w)
    d.line([(172, 140), (160, 190)], fill=outline, width=w)
    d.rounded_rectangle((90, 186, 166, 244), radius=14, fill=(200, 200, 205), outline=outline, width=w)
    d.line([(96, 206), (160, 206)], fill=outline, width=8)
    d.line([(96, 224), (160, 224)], fill=outline, width=8)

    if offline:
        d.ellipse((150, 150, 252, 252), fill=(215, 50, 50), outline=(255, 255, 255), width=10)
        d.line([(176, 176), (226, 226)], fill=(255, 255, 255), width=16)
        d.line([(226, 176), (176, 226)], fill=(255, 255, 255), width=16)

    return img.resize((size, size), Image.LANCZOS)


def write_ico(path):
    bulb_image(DEFAULT_FILL, size=256).save(
        path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    )
