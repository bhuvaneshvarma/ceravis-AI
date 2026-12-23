import re

from schemas.cameras import Camera, FILE_EXCLUDE, room_id
from config.config_store import ConfigStore


def _id_of(raw: dict) -> str:
    return str(raw.get("camera_id") or room_id(raw.get("room_name", "")))


DEVICE_LABEL_PREFIX = "CAM"
_LABEL_RE = re.compile(rf"^{DEVICE_LABEL_PREFIX}_(\d+)$")


def _label_index(label: str) -> int:
    match = _LABEL_RE.match((label or "").strip().upper())
    return int(match.group(1)) if match else 0


def _format_label(index: int) -> str:
    return f"{DEVICE_LABEL_PREFIX}_{index:02d}"


def _highest_index(raws: list[dict]) -> int:
    return max((_label_index(raw.get("device_label", "")) for raw in raws),
               default=0)


class CameraConfig:

    def __init__(self) -> None:

        self.store = ConfigStore()

    def get_all(self) -> list[Camera]:

        cameras = self.store.load(
            "cameras.json"
        )

        return [
            Camera(**camera)
            for camera in cameras
        ]

    def get_enabled(self) -> list[Camera]:

        return [
            camera
            for camera in self.get_all()
            if camera.is_enabled
        ]

    def get_by_id(
        self,
        camera_id: str
    ) -> Camera | None:

        for camera in self.get_all():

            if camera.camera_id == camera_id:
                return camera

        return None

    @staticmethod
    def _canon(text: str) -> str:
        return (text or "").strip().upper().replace(" ", "_")

    def get_by_label(
        self,
        label: str
    ) -> Camera | None:
        key = self._canon(label)

        if not key:
            return None

        for camera in self.get_all():

            if key in (
                self._canon(camera.camera_name),
                self._canon(camera.room_name),
                self._canon(camera.camera_id),
            ):
                return camera

        return None

    def ensure_device_labels(self) -> int:
        cameras = self.store.load(
            "cameras.json"
        )

        highest = _highest_index(cameras)
        taken: set[str] = set()
        changed = 0

        for raw in cameras:

            label = (raw.get("device_label") or "").strip().upper()

            if _label_index(label) and label not in taken:

                if raw.get("device_label") != label:
                    raw["device_label"] = label
                    changed += 1

            else:

                highest += 1
                raw["device_label"] = _format_label(highest)
                changed += 1

            taken.add(raw["device_label"])

        if changed:

            self.store.save(
                "cameras.json",
                cameras
            )

        return changed

    def add(
        self,
        camera: Camera
    ) -> None:

        cameras = self.store.load(
            "cameras.json"
        )

        if not (camera.device_label or "").strip():

            camera.device_label = _format_label(
                _highest_index(cameras) + 1
            )

        cameras.append(
            camera.model_dump(exclude=FILE_EXCLUDE)
        )

        self.store.save(
            "cameras.json",
            cameras
        )

    def update(
        self,
        camera_id: str,
        updated_camera: Camera
    ) -> bool:

        cameras = self.store.load(
            "cameras.json"
        )

        updated = False

        for index, camera in enumerate(cameras):

            if (
                _id_of(camera)
                == camera_id
            ):

                if not (updated_camera.device_label or "").strip():
                    updated_camera.device_label = (
                        camera.get("device_label") or ""
                    )

                cameras[index] = (
                    updated_camera.model_dump(exclude=FILE_EXCLUDE)
                )

                updated = True

                break

        if updated:

            self.store.save(
                "cameras.json",
                cameras
            )

        return updated

    def delete(
        self,
        camera_id: str
    ) -> bool:

        cameras = self.store.load(
            "cameras.json"
        )

        original_count = len(cameras)

        cameras = [
            camera
            for camera in cameras
            if (
                _id_of(camera)
                != camera_id
            )
        ]

        if (
            len(cameras)
            == original_count
        ):
            return False

        self.store.save(
            "cameras.json",
            cameras
        )

        return True
