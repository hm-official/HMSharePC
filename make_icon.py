from PIL import Image, ImageDraw

S = 256
im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.ellipse((8, 8, S - 8, S - 8), fill=(30, 111, 255, 255))
pts = [(170, 80), (86, 128), (170, 176)]
d.line([pts[0], pts[1]], fill="white", width=10)
d.line([pts[1], pts[2]], fill="white", width=10)
for x, y in pts:
    d.ellipse((x - 24, y - 24, x + 24, y + 24), fill="white")
im.save("icon.ico", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
print("icon.ico created")
