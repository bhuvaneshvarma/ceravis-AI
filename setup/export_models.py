#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _env(key: str, default: str) -> str:
    v = os.environ.get(key, "").strip()
    return v or default


def _settings():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "edge"))
    try:
        from config.settings import settings
        return settings
    except Exception:
        return None


def _cfg(name: str, default: str) -> str:
    s = _settings()
    return str(getattr(s, name)) if s is not None else _env(name.upper(), default)


def _models_dir() -> Path:
    return Path(_cfg("models_dir", str(Path(__file__).resolve().parents[1] / "edge" / "models")))


def _have(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _trtexec() -> str | None:
    found = shutil.which("trtexec")
    if found:
        return found
    jetpack_path = Path("/usr/src/tensorrt/bin/trtexec")
    return str(jetpack_path) if jetpack_path.exists() else None


ONNX_OPSET = 17


def _tensorrt_version() -> str | None:
    try:
        import tensorrt
        return str(tensorrt.__version__)
    except Exception:
        return None


def _board() -> str:
    try:
        return Path("/proc/device-tree/compatible").read_bytes().replace(b"\0", b" ").decode().strip()
    except OSError:
        return ""


def _fingerprint_path(engine: Path) -> Path:
    return engine.with_name(engine.name + ".json")


class Model:
    def __init__(self, name: str, onnx: Path, engine: Path | None = None,
                 shapes: list[str] | None = None) -> None:
        self.name, self.onnx, self.engine, self.shapes = name, onnx, engine, shapes

    def ensure_onnx(self) -> bool:
        if _have(self.onnx):
            return True
        self.onnx.parent.mkdir(parents=True, exist_ok=True)
        return self._make_onnx()

    def _make_onnx(self) -> bool:
        raise NotImplementedError

    IDENTITY = ("onnx_sha256", "tensorrt", "board", "shapes")

    def fingerprint(self, known: dict | None = None) -> dict | None:
        trt = _tensorrt_version()
        if trt is None or not _have(self.onnx):
            return None
        st = self.onnx.stat()
        unchanged = bool(known) and (known.get("onnx_size"), known.get("onnx_mtime_ns")) \
            == (st.st_size, st.st_mtime_ns)
        return {"onnx_sha256": known["onnx_sha256"] if unchanged else _sha256(self.onnx),
                "onnx_size": st.st_size, "onnx_mtime_ns": st.st_mtime_ns,
                "tensorrt": trt, "board": _board(), "shapes": self.shapes or []}

    @classmethod
    def _same(cls, a: dict | None, b: dict | None) -> bool:
        return bool(a) and bool(b) and all(a.get(k) == b.get(k) for k in cls.IDENTITY)

    @staticmethod
    def _recorded(engine: Path) -> dict | None:
        try:
            return json.loads(_fingerprint_path(engine).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def build_engine(self, reuse_from: "list[Path] | Path | None" = None) -> None:
        if self.engine is None:
            return
        if not _have(self.onnx):
            print(f"[skip] {self.engine.name}: missing {self.onnx}")
            return
        have = self._recorded(self.engine) if _have(self.engine) else None
        want = self.fingerprint(have)
        if _have(self.engine):
            if want is None or have is None or self._same(have, want):
                print(f"[skip] {self.engine.name} already built")
                return
            print(f"[stale] {self.engine.name} was built for TensorRT {have.get('tensorrt')} "
                  "or another ONNX — building it again")
            self.engine.unlink()
        folders = [reuse_from] if isinstance(reuse_from, Path) else (reuse_from or [])
        if want is not None and any(self._reuse(f, want) for f in folders):
            return
        self._build()
        if want is not None and _have(self.engine):
            _fingerprint_path(self.engine).write_text(json.dumps(want, indent=2),
                                                      encoding="utf-8")

    def _reuse(self, folder: Path, want: dict) -> bool:
        try:
            old = folder / self.engine.relative_to(_models_dir())
        except ValueError:
            return False
        if not _have(old) or not self._same(self._recorded(old), want):
            return False
        self.engine.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old, self.engine)
        _fingerprint_path(self.engine).write_text(json.dumps(want, indent=2), encoding="utf-8")
        print(f"[reuse] {self.engine.name}: identical ONNX, TensorRT and board")
        return True

    def _build(self) -> None:
        trtexec = _trtexec()
        if trtexec is None:
            print("[error] trtexec not found — is the JetPack TensorRT "
                  "component installed? (expected /usr/src/tensorrt/bin/trtexec)")
            return
        self.engine.parent.mkdir(parents=True, exist_ok=True)
        cmd = [trtexec, f"--onnx={self.onnx}", "--fp16", f"--saveEngine={self.engine}",
               "--memPoolSize=workspace:2048"] + (self.shapes or [])
        print(f"[trtexec] {self.onnx.name} -> {self.engine.name}  (FP16, ~3-8 min)")
        rc = subprocess.run(cmd).returncode
        if rc != 0 and self.shapes:
            print("[trtexec] retrying without batch shapes (fixed-batch ONNX)")
            rc = subprocess.run([a for a in cmd if a not in self.shapes]).returncode
        if rc == 0 and _have(self.engine):
            print(f"[ok] {self.engine}")
        else:
            print(f"[error] trtexec failed (rc={rc}) for {self.engine.name}")


class YoloModel(Model):
    def __init__(self, name: str, weights: str, engine: Path, imgsz: int,
                 batch: int = 1) -> None:
        shapes = None
        if batch > 1:
            s = f"3x{imgsz}x{imgsz}"
            shapes = [f"--minShapes=images:1x{s}", f"--optShapes=images:{batch}x{s}",
                      f"--maxShapes=images:{batch}x{s}"]
        super().__init__(name, engine.with_suffix(".onnx"), engine, shapes)
        self.weights, self.imgsz, self.dynamic = weights, imgsz, batch > 1

    def _make_onnx(self) -> bool:
        try:
            from ultralytics import YOLO
        except ImportError:
            print(f"[skip] {self.onnx.name}: ultralytics not installed — the release "
                  "bundle carries it (setup/make_release.sh), or run "
                  "setup/export_engines.sh once")
            return False
        print(f"[onnx] {self.weights} -> {self.onnx}  (imgsz={self.imgsz}, cpu, "
              f"{'dynamic batch' if self.dynamic else 'batch 1'}, opset {ONNX_OPSET})")
        here = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="ceravis-onnx-") as tmp:
            os.chdir(tmp)
            try:
                model = YOLO(self.weights)
                try:
                    out = model.export(format="onnx", imgsz=self.imgsz, device="cpu",
                                       dynamic=self.dynamic, opset=ONNX_OPSET)
                except Exception as exc:
                    if not self.dynamic:
                        raise
                    print(f"[onnx] dynamic export failed ({exc}) — exporting batch 1")
                    out = model.export(format="onnx", imgsz=self.imgsz, device="cpu",
                                       opset=ONNX_OPSET)
                shutil.move(out, self.onnx)
            finally:
                os.chdir(here)
        print(f"[ok] {self.onnx}")
        return True


def catalog() -> list[Model]:
    det_engine = Path(_cfg("detection_model_path", "models/detection/yolo26m.engine"))
    pose_engine = Path(_cfg("pose_model_path", "models/pose/yolo26m-pose.engine"))
    return [
        YoloModel("detection", _cfg("detection_weights", "yolo26m.pt"), det_engine,
                  imgsz=int(_cfg("detection_input_size", "640")),
                  batch=max(1, int(_cfg("detection_max_batch", "4")))),
        YoloModel("pose", _cfg("pose_weights", "yolo26m-pose.pt"), pose_engine,
                  imgsz=int(_cfg("pose_input_size", "640"))),
    ]


def remove_leftover_weights(edge: Path | None = None) -> None:
    edge = edge or Path(__file__).resolve().parents[1] / "edge"
    for name in {_cfg("detection_weights", "yolo26m.pt"), _cfg("pose_weights", "yolo26m-pose.pt")}:
        stale = edge / Path(name).name
        if stale.suffix == ".pt" and stale.is_file():
            stale.unlink()
            print(f"[clean] removed {stale} (only the ONNX export needed it)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Build the AI models: ONNX (--onnx-only), then this device's TensorRT engines.")
    ap.add_argument("--onnx-only", action="store_true", help="stage 1: the ONNX models only")
    ap.add_argument("--reuse-from", type=Path, metavar="DIR", action="append",
                    help="take an engine from DIR only when its fingerprint matches exactly "
                         "(repeatable: the first folder that matches)")
    ap.add_argument("--fingerprint", action="store_true",
                    help="record missing engine fingerprints, print the files to ship")
    ap.add_argument("--list", action="store_true",
                    help="print each model's ONNX path under MODELS_DIR (missing ones marked)")
    ap.add_argument("--quick", action="store_true",
                    help="exit at once when every engine exists")
    args = ap.parse_args(argv)
    onnx_only = args.onnx_only
    models = catalog()
    if args.list:
        for m in models:
            rel = m.onnx.relative_to(_models_dir()).as_posix()
            print(rel if _have(m.onnx) else f"missing {rel}")
        return 0
    if args.fingerprint:
        print(f"DIR {_models_dir()}")
        for m in models:
            if not _have(m.onnx):
                print(f"MISSING {m.onnx.relative_to(_models_dir()).as_posix()}")
                continue
            print(f"FILE {m.onnx.relative_to(_models_dir()).as_posix()}")
            if m.engine is None or not _have(m.engine):
                continue
            if m._recorded(m.engine) is None:
                want = m.fingerprint()
                if want is None:
                    print(f"NOTRT {m.engine.name}")
                    continue
                _fingerprint_path(m.engine).write_text(json.dumps(want, indent=2), encoding="utf-8")
            for f in (m.engine, _fingerprint_path(m.engine)):
                print(f"FILE {f.relative_to(_models_dir()).as_posix()}")
        return 0
    if args.quick and all(_have(m.engine) for m in models if m.engine is not None):
        return 0
    ready = [m.ensure_onnx() for m in models]
    if all(ready):
        remove_leftover_weights()
    if onnx_only:
        missing = [m.name for m, ok in zip(models, ready) if not ok]
        print(f"[done] ONNX pass complete — {'missing: ' + ', '.join(missing) if missing else 'all present'}"
              f" in {_models_dir()}")
        return 1 if missing else 0
    for m in models:
        m.build_engine(args.reuse_from)
    return 0


if __name__ == "__main__":
    sys.exit(main())
