"""A small U-Net that outputs forest probability per pixel."""
import numpy as np
import torch
from torch import nn

from .config import BANDS
from .raster import ndvi

IN_CHANNELS = len(BANDS) + 1  # bands + NDVI


def _block(cin, cout):
    return nn.Sequential(
        nn.Conv2d(cin, cout, 3, padding=1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True),
        nn.Conv2d(cout, cout, 3, padding=1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True),
    )


class UNet(nn.Module):
    def __init__(self, in_channels=IN_CHANNELS, base=24):
        super().__init__()
        widths = [base, base * 2, base * 4, base * 8]
        self.down = nn.ModuleList()
        cin = in_channels
        for w in widths:
            self.down.append(_block(cin, w))
            cin = w
        self.up = nn.ModuleList(nn.ConvTranspose2d(w * 2, w, 2, stride=2) for w in widths[-2::-1])
        self.merge = nn.ModuleList(_block(w * 2, w) for w in widths[-2::-1])
        self.head = nn.Conv2d(base, 1, 1)

    def forward(self, x):
        skips = []
        for i, block in enumerate(self.down):
            x = block(x if i == 0 else nn.functional.max_pool2d(x, 2))
            skips.append(x)
        for up, merge, skip in zip(self.up, self.merge, skips[-2::-1]):
            x = merge(torch.cat([up(x), skip], dim=1))
        return self.head(x)


def features(image):
    """Model input from reflectance (bands, h, w)."""
    return np.concatenate([image * 4.0, ndvi(image)[None]]).astype(np.float32)


def device():
    return torch.device("mps" if torch.backends.mps.is_available() else "cpu")


def save(model, path, metrics):
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {k: v.cpu() for k, v in model.state_dict().items()}
    torch.save({"state": state, "metrics": metrics}, path)


def load(path, dev=None):
    if not path.exists():
        raise FileNotFoundError(f"No trained model at {path}. Run: python -m forestwatch.train")
    saved = torch.load(path, map_location="cpu", weights_only=True)
    model = UNet()
    model.load_state_dict(saved["state"])
    return model.to(dev or device()).eval()


@torch.no_grad()
def predict(model, image, tile=256, overlap=32, batch=4):
    """Forest probability (h, w), computed in overlapping tiles to avoid seams."""
    x = features(image)
    _, h, w = x.shape
    step = tile - 2 * overlap
    pad_h = (step - h % step) % step
    pad_w = (step - w % step) % step
    padded = np.pad(x, ((0, 0), (overlap, pad_h + overlap), (overlap, pad_w + overlap)), mode="symmetric")
    out = np.zeros((h + pad_h, w + pad_w), np.float32)
    corners = [(r, c) for r in range(0, h + pad_h, step) for c in range(0, w + pad_w, step)]
    dev = next(model.parameters()).device
    for i in range(0, len(corners), batch):
        chunk = corners[i:i + batch]
        tiles = np.stack([padded[:, r:r + tile, c:c + tile] for r, c in chunk])
        probs = torch.sigmoid(model(torch.from_numpy(tiles).to(dev))).cpu().numpy()[:, 0]
        for (r, c), p in zip(chunk, probs):
            out[r:r + step, c:c + step] = p[overlap:overlap + step, overlap:overlap + step]
    return out[:h, :w]
