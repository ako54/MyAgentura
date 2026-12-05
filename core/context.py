"""Контекст текущего запроса (свой у каждого потока): id чата и очередь файлов на отправку."""
import threading

_tl = threading.local()


def set_chat(chat_id):
    _tl.chat_id = chat_id
    _tl.outbox = []
    _tl.images = []


def chat_id():
    return getattr(_tl, "chat_id", None)


def chat_key() -> int:
    return chat_id() or 0


class _Outbox:
    """Файлы (пути) и сообщения, которые инструменты хотят отправить пользователю."""

    def _lst(self) -> list:
        if not hasattr(_tl, "outbox"):
            _tl.outbox = []
        return _tl.outbox

    def append(self, item):
        self._lst().append(str(item))

    def drain(self) -> list[str]:
        items, _tl.outbox = self._lst(), []
        return items

    def __bool__(self):
        return bool(self._lst())

    def __len__(self):
        return len(self._lst())


OUTBOX = _Outbox()

# ---------------- картинки для самой модели (например, скриншот) ----------------
VISION = False          # выставляется при запуске, если модель умеет изображения
MAX_IMG_SIDE = 1280


def attach_image(img) -> float:
    """Кладёт PIL-изображение в очередь: агент покажет его модели следующим сообщением.
    Возвращает коэффициент масштаба (координаты экрана = координаты на картинке × k) или 0, если зрения нет."""
    if not VISION:
        return 0.0
    import base64
    import io
    k = max(img.size) / MAX_IMG_SIDE if max(img.size) > MAX_IMG_SIDE else 1.0
    im = img.copy()
    im.thumbnail((MAX_IMG_SIDE, MAX_IMG_SIDE))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=85)
    if not hasattr(_tl, "images"):
        _tl.images = []
    _tl.images.append(base64.b64encode(buf.getvalue()).decode())
    return k


def drain_images() -> list[str]:
    items = getattr(_tl, "images", [])
    _tl.images = []
    return items
