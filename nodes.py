"""
ComfyUI-fal-Seedance
Кастомные ноды для генерации видео Seedance (ByteDance) через fal.ai.

Поддерживаются:
  - Seedance 2.5: Video (text / image, +end frame), Reference-to-Video
    (до 30 картинок, 10 видео, 10 аудио; правка и продолжение видео),
    уровень flash, черновик с досчётом в 1080p / 4K
  - Seedance 2.0: Text-to-Video, Image-to-Video (+end frame), Reference-to-Video
    (референсы: до 9 картинок, до 3 видео, до 3 аудио), уровни fast и mini

API-ключ: переменная окружения FAL_KEY или файл config.ini рядом с этим файлом:
    [API]
    FAL_KEY = ваш-ключ
"""

import os
import io
import re
import json
import configparser
import tempfile

import numpy as np
import requests

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import fal_client
except ImportError:
    fal_client = None

# Нативный тип VIDEO появился в ComfyUI в 2025 году; на старых сборках
# нода вернёт только URL и локальный путь.
try:
    from comfy_api.input_impl import VideoFromFile
except ImportError:
    try:
        from comfy_api.input_impl.video_types import VideoFromFile
    except ImportError:
        VideoFromFile = None

try:
    import folder_paths
except ImportError:
    folder_paths = None


# ---------------------------------------------------------------------------
# ключ и утилиты
# ---------------------------------------------------------------------------

def _ensure_api_key():
    if os.environ.get("FAL_KEY"):
        return
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
    if os.path.isfile(cfg_path):
        cfg = configparser.ConfigParser()
        # На Windows configparser по умолчанию читает в cp1252 и падает
        # на кириллице — пробуем несколько кодировок.
        for enc in ("utf-8-sig", "utf-8", "cp1251", None):
            try:
                cfg.read(cfg_path, encoding=enc)
                break
            except (UnicodeDecodeError, configparser.Error):
                cfg = configparser.ConfigParser()
                continue
        key = cfg.get("API", "FAL_KEY", fallback="").strip()
        if key and "ваш" not in key and "<" not in key:
            os.environ["FAL_KEY"] = key
            return
    raise RuntimeError(
        "FAL_KEY не найден. Укажите ключ в config.ini (секция [API]) "
        "или в переменной окружения FAL_KEY. Ключ создаётся на "
        "https://fal.ai/dashboard/keys"
    )


def _require_deps():
    if fal_client is None:
        raise RuntimeError(
            "Модуль fal_client не установлен. Выполните: pip install fal-client"
        )
    _ensure_api_key()


def _tensor_batch_to_pil(image_tensor):
    """IMAGE-тензор ComfyUI (B,H,W,C float 0..1) -> список PIL.Image."""
    if Image is None:
        raise RuntimeError("Pillow не установлен: pip install pillow")
    images = []
    arr = image_tensor.cpu().numpy() if hasattr(image_tensor, "cpu") else np.asarray(image_tensor)
    if arr.ndim == 3:
        arr = arr[None, ...]
    for frame in arr:
        frame = np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        images.append(Image.fromarray(frame))
    return images


def _fal_upload(path, label=None):
    """upload_file с контекстом: имя файла, HTTP-код и подсказка вместо
    голого httpx.HTTPStatusError со ссылкой на MDN."""
    label = label or os.path.basename(str(path))
    try:
        return fal_client.upload_file(path)
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status is not None:
            hint = {401: "проверь FAL_KEY", 403: "у ключа нет прав",
                    413: "файл слишком велик для провайдера",
                    429: "слишком много запросов, повтори позже"}.get(status)
            raise RuntimeError(
                f"Не удалось загрузить «{label}» в fal storage: HTTP {status}"
                + (f" — {hint}" if hint else "")) from e
        raise RuntimeError(
            f"Не удалось загрузить «{label}» в fal storage "
            f"({type(e).__name__}: {e})") from e


def _upload_pil(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(buf.read())
        tmp = f.name
    try:
        return _fal_upload(tmp, "картинка входа")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _upload_image_input(image_tensor, limit=1):
    """Загружает первые `limit` кадров IMAGE-входа в fal storage, возвращает URL'ы."""
    urls = []
    for img in _tensor_batch_to_pil(image_tensor)[:limit]:
        urls.append(_upload_pil(img))
    return urls


def _probe_codec_info(path):
    """(кодек, профиль, pix_fmt) первого видеопотока или None — чтобы видеть,
    что реально пришло от провайдера (например, доехали ли 10/12 бит)."""
    try:
        import av
        with av.open(path) as c:
            cc = c.streams.video[0].codec_context
            return cc.name, (cc.profile or None), cc.pix_fmt
    except Exception:
        return None


def _bits_from_pix_fmt(pix_fmt):
    """yuv444p12le -> 12, yuv420p10le -> 10, yuv420p -> 8."""
    m = re.search(r"p(\d{2})(?:le|be)$", pix_fmt or "")
    return int(m.group(1)) if m else 8


def _probe_video_info(path):
    """(длительность_с, ширина, высота) по метаданным контейнера — так видео
    увидит fal. Любое поле может быть None."""
    dur = w = h = None
    try:
        import av
        with av.open(path) as c:
            if c.duration:
                dur = c.duration / 1_000_000.0  # микросекунды
            v = c.streams.video[0]
            if dur is None and v.duration and v.time_base:
                dur = float(v.duration * v.time_base)
            w, h = v.codec_context.width, v.codec_context.height
    except Exception:
        pass
    return dur, w, h


def _probe_container_duration(path):
    return _probe_video_info(path)[0]


def _ffmpeg_exe():
    import shutil
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _mktmp_mp4():
    fd, tmp = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    return tmp


def _reencode_video(src_path):
    """Перекодирует видео в чистый H.264 mp4 с корректными тайм-метками.

    Ролики из Unreal/NLE часто имеют битые pts: локальный плеер их играет,
    а парсер fal видит «1 кадр» (0.04 с) и отклоняет запрос.
    После кодирования длительность проверяется по метаданным контейнера
    (как её увидит fal); если она всё ещё битая — запасной путь через ffmpeg.
    Возвращает (путь_tmp, длительность_с)."""
    import av
    from fractions import Fraction

    with av.open(src_path) as inp:
        vstream = inp.streams.video[0]
        rate = vstream.average_rate or vstream.guessed_rate or Fraction(24, 1)
        cc = vstream.codec_context
        width = cc.width - (cc.width % 2)
        height = cc.height - (cc.height % 2)

        tmp = _mktmp_mp4()
        time_base = Fraction(rate.denominator, rate.numerator)
        n = 0
        with av.open(tmp, "w") as out:
            out_v = out.add_stream("h264", rate=rate)
            out_v.width = width
            out_v.height = height
            out_v.pix_fmt = "yuv420p"
            out_v.options = {"crf": "18", "preset": "fast"}
            try:
                out_v.codec_context.time_base = time_base
            except Exception:
                pass
            for frame in inp.decode(vstream):
                frame = frame.reformat(width=width, height=height,
                                       format="yuv420p")
                # явные тайм-метки: кадр i в момент i/fps
                frame.pts = n
                frame.time_base = time_base
                for pkt in out_v.encode(frame):
                    out.mux(pkt)
                n += 1
            for pkt in out_v.encode():
                out.mux(pkt)

    expected = n / float(rate)
    got = _probe_container_duration(tmp)
    if got is not None and abs(got - expected) < max(0.5, expected * 0.2):
        return tmp, expected

    # PyAV не справился — пробуем ffmpeg (идёт в комплекте VideoHelperSuite)
    print(f"[fal] контейнер после PyAV: {got} с вместо {expected:.2f} с, "
          f"пробую ffmpeg")
    exe = _ffmpeg_exe()
    if exe:
        import subprocess
        tmp2 = _mktmp_mp4()
        cmd = [exe, "-y", "-r", str(rate), "-i", src_path, "-an",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
               "-preset", "fast", "-movflags", "+faststart", tmp2]
        proc = subprocess.run(cmd, capture_output=True)
        got2 = _probe_container_duration(tmp2) if proc.returncode == 0 else None
        if got2 is not None and abs(got2 - expected) < max(0.5, expected * 0.2):
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return tmp2, expected
        try:
            os.unlink(tmp2)
        except OSError:
            pass
    raise RuntimeError(
        f"Не удалось получить видео с корректной длительностью: контейнер "
        f"показывает {got} с при ожидаемых {expected:.2f} с. Прогони ролик "
        f"через ffmpeg вручную: ffmpeg -r {rate} -i вход.mp4 -c:v libx264 "
        f"-pix_fmt yuv420p выход.mp4"
    )


def _probe_video_fps(path):
    """Частота кадров видеопотока (float, например 23.976) или None."""
    try:
        import av
        with av.open(path) as c:
            v = c.streams.video[0]
            rate = v.average_rate or v.guessed_rate or v.base_rate
            return float(rate) if rate else None
    except Exception:
        return None


def _upload_video_input(video, label="видео", min_duration=2.0, check=None):
    """VIDEO-вход ComfyUI -> URL в fal storage. Возвращает (url, dur, w, h)."""
    return _upload_video_input_ex(video, label, min_duration, check)[:4]


def _upload_video_input_ex(video, label="видео", min_duration=2.0, check=None):
    """То же, что _upload_video_input, плюс частота кадров исходника.

    Здоровые файлы грузятся как есть; если метаданные контейнера битые
    (Unreal/NLE) — видео перекодируется. Возвращает (url, dur, w, h, fps).
    check(label, dur, w, h, fps, байты) вызывается перед самой загрузкой —
    чтобы отказать по лимитам модели, не тратя время на аплоад."""
    if isinstance(video, str) and video.lower().startswith(("http://", "https://")):
        return video, None, None, None, None

    # получаем локальный файл-источник
    src, tmp_src = None, None
    if isinstance(video, str):
        if not os.path.isfile(video):
            raise RuntimeError(f"Видео не найдено: {video}")
        src = video
    else:
        if hasattr(video, "get_stream_source"):
            try:
                s = video.get_stream_source()
                if isinstance(s, str) and os.path.isfile(s):
                    src = s
            except Exception:
                pass
        if src is None:
            fd, tmp_src = tempfile.mkstemp(suffix=".mp4")
            os.close(fd)
            video.save_to(tmp_src)
            src = tmp_src

    tmp_enc = None
    try:
        dur, w, h = _probe_video_info(src)
        if dur is not None and dur > 0.5:
            # контейнер здоровый — грузим оригинал без перекодировки
            print(f"[fal] {label}: {dur:.2f} с, {w}x{h} (без перекодировки)")
        else:
            try:
                tmp_enc, dur = _reencode_video(src)
                _, w, h = _probe_video_info(tmp_enc)
                src = tmp_enc
                print(f"[fal] {label}: {dur:.2f} с после перекодировки")
            except ImportError:
                dur = None  # нет PyAV — грузим как есть
        if min_duration and dur is not None and dur < min_duration:
            raise RuntimeError(
                f"Референс-{label} слишком короткое: {dur:.2f} с "
                f"(fal требует 2–15 с суммарно). Похоже, в видео-вход "
                f"попал одиночный кадр — подключи полноценный ролик."
            )
        fps = _probe_video_fps(src)
        if check is not None:
            check(label, dur, w, h, fps, os.path.getsize(src))
        return _fal_upload(src, label), dur, w, h, fps
    finally:
        for p in (tmp_src, tmp_enc):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _upload_audio_input(audio):
    """AUDIO-вход ComfyUI ({'waveform': (B,C,T), 'sample_rate': int}) -> URL wav в fal storage."""
    import wave
    wf = audio["waveform"]
    sr = int(audio["sample_rate"])
    arr = wf[0].cpu().numpy() if hasattr(wf, "cpu") else np.asarray(wf)[0]  # (C, T)
    arr = np.clip(arr, -1.0, 1.0)
    pcm = (arr * 32767.0).astype("<i2")
    fd, tmp = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(pcm.shape[0])
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.T.tobytes())
        return _fal_upload(tmp, "аудио входа")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _split_media_refs(text):
    """Разбор поля со ссылками: и многострочного, и однострочного.
    Разделители — перевод строки, запятая и точка с запятой. Строка вида
    data:... не режется по запятой, иначе развалится base64."""
    out = []
    for line in (str(text) if text is not None else "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("data:"):
            out.append(line)          # data-URI содержит запятую — не трогаем
            continue
        for part in re.split(r"[,;]", line):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _resolve_media_list(text, limit):
    """Поле со ссылками: URL или локальный путь, по одному на строку либо
    несколько через запятую.
    Локальные файлы загружаются в fal storage. Строки, не похожие ни на путь,
    ни на URL (например «0» от сдвига виджетов старой ноды), пропускаются
    с предупреждением. Референсы сверх лимита отбрасываются с громким
    предупреждением — молча терять их нельзя."""
    urls = []
    lines = _split_media_refs(text)
    if limit is not None and limit <= 0:
        if lines:
            print(f"[fal] ВНИМАНИЕ: лимит референсов уже исчерпан — строки "
                  f"({len(lines)} шт) НЕ отправлены: " + ", ".join(lines[:3])
                  + (" …" if len(lines) > 3 else ""))
        return urls
    if limit is not None and len(lines) > limit:
        print(f"[fal] ВНИМАНИЕ: референсов {len(lines)} больше лимита {limit} — "
              f"использованы первые {limit}, остальные НЕ отправлены: "
              + ", ".join(lines[limit:limit + 3])
              + (" …" if len(lines) > limit + 3 else ""))
        lines = lines[:limit]
    for line in lines:
        if line.lower().startswith(("http://", "https://", "data:")):
            urls.append(line)
        elif os.path.isfile(line):
            urls.append(_fal_upload(line))
        elif any(ch in line for ch in "/\\.") :
            raise RuntimeError(f"Файл не найден и это не URL: {line}")
        else:
            print(f"[fal] строка «{line}» не похожа на путь или URL — пропускаю "
                  f"(если нода старая, пересоздай её: Fix node / удалить и добавить)")
    return urls


def _run_request(endpoint, arguments, est_seconds=120):
    """Отправляет запрос на fal и ждёт результат, показывая прогресс в ComfyUI.

    Прогресс-бар ноды: реальный процент из логов fal (если модель его пишет),
    иначе — оценка по прошедшему времени относительно est_seconds.
    Нажатие Cancel в ComfyUI отменяет задачу и на стороне fal."""
    import re
    import time

    def _fal_error_text(exc):
        s = str(exc)
        msgs = re.findall(r"['\"]msg['\"]:\s*['\"]([^'\"]+)['\"]", s)
        text = "; ".join(msgs) if msgs else s
        low = s.lower()
        if ("content_policy_violation" in low or "partner_validation_failed" in low
                or "likeness" in low):
            text += ("\n  >> Это блокировка модерации провайдера (ByteDance/fal), "
                     "а не сбой ноды: контент отклонён из-за образа реального "
                     "человека / переноса личности. Повтор не поможет — модель "
                     "не обрабатывает такой материал. Используй синтетических "
                     "персонажей или контент, который проходит их проверку.")
        if "could not get lora" in low or "failed to download file" in low:
            text += ("\n  >> fal не смог скачать LoRA по ссылке. Чаще всего это "
                     "закрытый (gated) репозиторий Hugging Face: файл отдаётся "
                     "только после входа в аккаунт и принятия лицензии, а у "
                     "серверов fal токена нет — они получают 403. Скачай "
                     ".safetensors вручную, положи в ComfyUI/models/loras и "
                     "выбери его в слоте lora_N — нода зальёт файл в fal сама. "
                     "Если файл тяжелее 1 ГБ, используй версию меньшего размера (fp16 / меньший ранг).")
        return text

    def _is_transient(exc):
        """Временный сбой на стороне fal — есть смысл повторить."""
        s = str(exc).lower()
        return any(t in s for t in (
            "downstream_service_unavailable", "downstream service unavailable",
            "502", "503", "504", "gateway timeout", "service unavailable",
            "bad gateway", "timed out", "timeout", "connection",
        ))

    try:
        from comfy.utils import ProgressBar
        pbar = ProgressBar(100)
    except Exception:
        pbar = None
    try:
        import comfy.model_management as mm
    except ImportError:
        mm = None

    def set_progress(value):
        if pbar is not None:
            pbar.update_absolute(int(min(99, max(0, value))), 100)

    try:
        handler = fal_client.submit(endpoint, arguments=arguments)
    except Exception as e:
        raise RuntimeError(f"fal отклонил запрос: {_fal_error_text(e)}") from e
    start = time.time()
    seen_logs = set()
    percent_re = re.compile(r"(\d{1,3})\s*%")
    log_percent = 0
    last_queue_pos = None
    transient_hits = 0
    MAX_TRANSIENT = 8  # переживаем ~кратковременные сбои шлюза fal

    while True:
        # реагируем на Cancel в ComfyUI
        if mm is not None:
            try:
                mm.throw_exception_if_processing_interrupted()
            except Exception:
                try:
                    handler.cancel()
                    print(f"[fal {endpoint}] задача отменена")
                except Exception:
                    pass
                raise

        try:
            status = handler.status(with_logs=True)
            transient_hits = 0
        except Exception as e:
            if _is_transient(e) and transient_hits < MAX_TRANSIENT:
                transient_hits += 1
                wait = min(30, 3 * transient_hits)
                print(f"[fal {endpoint}] временный сбой fal "
                      f"({_fal_error_text(e)}), повтор {transient_hits}/"
                      f"{MAX_TRANSIENT} через {wait} с")
                time.sleep(wait)
                continue
            raise RuntimeError(f"fal вернул ошибку: {_fal_error_text(e)}") from e
        status_name = type(status).__name__

        for log in (getattr(status, "logs", None) or []):
            msg = (log or {}).get("message", "")
            if msg and msg not in seen_logs:
                seen_logs.add(msg)
                print(f"[fal {endpoint}] {msg}")
                m = percent_re.search(msg)
                if m:
                    log_percent = max(log_percent, min(100, int(m.group(1))))

        if status_name == "Completed":
            break
        if status_name == "Queued":
            pos = getattr(status, "position", None)
            if pos != last_queue_pos:
                last_queue_pos = pos
                print(f"[fal {endpoint}] в очереди, позиция: {pos}")
            set_progress(2)
        else:  # InProgress
            elapsed = time.time() - start
            estimated = 5 + (elapsed / max(est_seconds, 1)) * 90
            set_progress(max(estimated, log_percent))
        time.sleep(2)

    # получаем результат — с повтором на временных сбоях шлюза
    # (задача уже посчитана на fal, разовый 504 не должен её терять)
    result = None
    for attempt in range(MAX_TRANSIENT):
        try:
            result = handler.get()
            break
        except Exception as e:
            if _is_transient(e) and attempt < MAX_TRANSIENT - 1:
                wait = min(30, 3 * (attempt + 1))
                print(f"[fal {endpoint}] временный сбой при получении "
                      f"результата ({_fal_error_text(e)}), повтор "
                      f"{attempt + 1}/{MAX_TRANSIENT} через {wait} с")
                time.sleep(wait)
                continue
            raise RuntimeError(f"fal вернул ошибку: {_fal_error_text(e)}") from e
    if pbar is not None:
        pbar.update_absolute(100, 100)
    return result


def _est_video_seconds(duration, fast=False, ref=False):
    """Грубая оценка времени генерации для прогресс-бара, в секундах."""
    try:
        dur = int(duration)
    except (TypeError, ValueError):
        dur = 6  # auto
    est = 45 + dur * 18
    if ref:
        est += 60
    if fast:
        est *= 0.5
    return est


# ---------------------------------------------------------------------------
# предварительная оценка стоимости
# ---------------------------------------------------------------------------

_RES_H = {"480p": 480, "720p": 720, "1080p": 1080, "4k": 2160}

# Seedance: токены = w*h*24*сек/1024. Тарифы fal на ноябрь 2026, $ за 1000
# токенов: (без видео-референса, с видео-референсом) по разрешению.
_SD25_RATES = {"1080p": (0.0234, 0.0140), "4k": (0.0094, 0.0058)}
_SD25_RATE_BASE = (0.0214, 0.0128)    # 480p и 720p (~$0.47/с в 720p)
_SD25_FLASH_RATE = (0.014, 0.014 * 0.614)       # Flash: ~$0.30/с в 720p
_SD20_RATE_BASE = (0.014, 0.0086016)  # standard: 480p, 720p, 1080p
_SD20_RATE_4K = (0.008, 0.0048)
_SD20_FAST_RATE = (0.0112, 0.0112 * 0.6)        # ~$0.24/с в 720p
_SD20_MINI_RATE = (0.007, 0.0042)     # ~$0.15/с в 720p


def _seedance_rate(endpoint, resolution, has_video=False):
    """$ за токен для Seedance 2.0 / 2.5 по уровню, разрешению и наличию
    видео-референса (с ним весь запрос считается по сниженному тарифу)."""
    if "seedance-2.5" in endpoint:
        pair = (_SD25_FLASH_RATE if "/flash/" in endpoint
                else _SD25_RATES.get(resolution, _SD25_RATE_BASE))
    elif "/mini/" in endpoint:
        pair = _SD20_MINI_RATE
    elif "/fast/" in endpoint:
        pair = _SD20_FAST_RATE
    else:
        pair = _SD20_RATE_4K if resolution == "4k" else _SD20_RATE_BASE
    return pair[1 if has_video else 0] / 1000

# GPT Image 2: $ за изображение (пиксели -> {low, medium, high})
_GPT_PRICES = [
    (1024 * 768, {"low": 0.005, "medium": 0.037, "high": 0.145}),
    (1024 * 1024, {"low": 0.006, "medium": 0.053, "high": 0.211}),
    (1024 * 1536, {"low": 0.005, "medium": 0.042, "high": 0.165}),
    (1920 * 1080, {"low": 0.005, "medium": 0.040, "high": 0.158}),
    (2560 * 1440, {"low": 0.007, "medium": 0.056, "high": 0.222}),
    (3840 * 2160, {"low": 0.012, "medium": 0.101, "high": 0.401}),
]
_GPT_PRESET_PX = {
    "auto": 1024 * 1024,
    "square": 1024 * 1024,
    "square_hd": 1536 * 1536,
    "portrait_4_3": 768 * 1024,
    "portrait_16_9": 1080 * 1920,
    "landscape_4_3": 1024 * 768,
    "landscape_16_9": 1920 * 1080,
}


def _px_dims(resolution, aspect_ratio):
    h = _RES_H.get(resolution, 720)
    ar = aspect_ratio if aspect_ratio and aspect_ratio != "auto" else "16:9"
    try:
        aw, ah = ar.split(":")
        w = int(h * int(aw) / int(ah))
    except (ValueError, ZeroDivisionError):
        w = int(h * 16 / 9)
    return w, h


def _video_cost_text(endpoint, args, extra_seconds=0.0, has_video=False):
    """Оценка цены Seedance. extra_seconds — длительность входного видео: с
    видео-референсом она оплачивается вместе с выходной, а весь запрос идёт
    по сниженному тарифу (has_video). Черновик 2.5 всегда считается в 480p."""
    draft = bool(args.get("draft"))
    resolution = "480p" if draft else args.get("resolution", "720p")
    w, h = _px_dims(resolution, args.get("aspect_ratio"))
    tokens_per_sec = w * h * 24 / 1024
    dur = args.get("duration")
    if "seedance-2." in endpoint:                       # 2.0 и 2.5
        per_sec = tokens_per_sec * _seedance_rate(endpoint, resolution, has_video)
        lo, hi = (4, 30) if "seedance-2.5" in endpoint else (4, 15)
        base = per_sec * extra_seconds                  # входное видео тоже в счёте
        tail = ((f", вход {extra_seconds:.1f} с" if extra_seconds else "")
                + (", тариф с видео-референсом" if has_video else "")
                + (", черновик 480p" if draft else ""))
        if dur in (None, "auto"):
            return (f"~${base + per_sec * lo:.2f}–${base + per_sec * hi:.2f} "
                    f"(auto, {lo}–{hi} с{tail})")
        return f"~${base + per_sec * int(dur):.2f} ({dur} с{tail})"


def _gpt_cost_text(args):
    size = args.get("image_size", "auto")
    if isinstance(size, dict):
        px = size.get("width", 1024) * size.get("height", 1024)
    else:
        px = _GPT_PRESET_PX.get(size, 1024 * 1024)
    prices = min(_GPT_PRICES, key=lambda row: abs(row[0] - px))[1]
    quality = args.get("quality", "high")
    if quality == "auto":
        quality = "high"
    n = args.get("num_images", 1)
    return f"~${prices[quality] * n:.3f} ({n} шт, {quality})"


def _run(endpoint, arguments, extra_seconds=0.0, has_video=False):
    print(f"[fal {endpoint}] ориентировочная стоимость: "
          f"{_video_cost_text(endpoint, arguments, extra_seconds, has_video)}")
    est = _est_video_seconds(
        arguments.get("duration"),
        fast=any(t in endpoint for t in ("/fast/", "/mini/", "/flash/")),
        ref="reference" in endpoint,
    )
    result = _run_request(endpoint, arguments, est)
    video = (result or {}).get("video") or {}
    url = video.get("url")
    if not url:
        raise RuntimeError(f"fal не вернул видео: {result}")
    return url


def _download(url, prefix, ext=None):
    out_dir = folder_paths.get_output_directory() if folder_paths else tempfile.gettempdir()
    os.makedirs(out_dir, exist_ok=True)
    if not ext:
        # расширение берём из URL (без query) — mp4/webm/mov/gif
        ext = os.path.splitext(url.split("?")[0].split("#")[0])[1].lower()
        if ext not in (".mp4", ".webm", ".mov", ".gif", ".mkv"):
            ext = ".mp4"
    idx = 0
    while True:
        path = os.path.join(out_dir, f"{prefix}_{idx:05d}{ext}")
        if not os.path.exists(path):
            break
        idx += 1
    import time
    last = None
    for i in range(5):
        try:
            resp = requests.get(url, stream=True, timeout=(15, 300))
            resp.raise_for_status()
            with open(path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
            return path
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError) as e:
            last = e
            wait = min(20, 3 * (i + 1))
            print(f"[fal] сбой загрузки видео ({type(e).__name__}), "
                  f"повтор {i + 1}/5 через {wait} с")
            time.sleep(wait)
    raise RuntimeError(
        f"Видео сгенерировано, но не скачалось с CDN fal ({type(last).__name__}). "
        f"Ссылка (выход video_url): {url}")


def _finish(url, prefix, ext=None):
    path = _download(url, prefix, ext)
    video_obj = VideoFromFile(path) if VideoFromFile else None
    return (video_obj, url, path)


DURATIONS_20 = ["auto"] + [str(i) for i in range(4, 16)]      # Seedance 2.0: auto, 4..15
ASPECTS_20 = ["auto", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]
ASPECTS_15 = ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]

RETURN_TYPES = ("VIDEO", "STRING", "STRING")
RETURN_NAMES = ("video", "video_url", "local_path")
CATEGORY = "fal/Seedance"


def _seed_arg(args, seed):
    if seed is not None and seed >= 0:
        args["seed"] = seed


# Обычный FLOAT-виджет (НЕ forceInput: скрытые входы ломают порядок
# widgets_values при перезагрузке окна — seed превращался в NaN).
# Провод подключается прямо к точке слева от виджета.
DURATION_OVERRIDE_INPUT = ("FLOAT", {
    "default": 0.0, "min": 0.0, "max": 60.0, "step": 0.1,
    "tooltip": "Если > 0 (или подключён провод) — перекрывает виджет "
               "duration. Секунды, округляются и зажимаются в допустимый "
               "диапазон.",
})


def _duration_value(duration, duration_override, lo, hi):
    """Выбор длительности: подключённый duration_override (секунды, FLOAT)
    имеет приоритет над комбо-виджетом."""
    if duration_override is not None and duration_override > 0:
        return str(max(lo, min(hi, int(round(duration_override)))))
    return duration


# ---------------------------------------------------------------------------
# Seedance 2.0
# ---------------------------------------------------------------------------

_SD20_RES = ["720p", "480p", "1080p", "4k"]
_SD_BITRATE = ["standard", "high"]
_SD_CODEC = ["auto", "H264", "H265"]
_SD_SEED20_INPUT = ("INT", {
    "default": -1, "min": -1, "max": 2147483647,
    "tooltip": "В текущей схеме fal у Seedance 2.0 входа seed нет: значение "
               "отправляется, но может не действовать"})
# новые виджеты 2.0 — только в конце optional, чтобы не сдвигать сохранённые
_SD20_MINI_INPUT = ("BOOLEAN", {
    "default": False,
    "tooltip": "Mini-уровень: ~$0.15/с в 720p (вдвое дешевле fast), только "
               "480p и 720p. Включён — перекрывает fast_mode"})
_SD20_BITRATE_INPUT = (_SD_BITRATE, {
    "default": "standard",
    "tooltip": "high — выше битрейт выходного файла; у Mini не применяется"})
_SD_CODEC_INPUT = (_SD_CODEC, {
    "default": "auto", "tooltip": "кодек выходного файла"})


def _sd20_endpoint(kind, fast_mode, mini_mode, resolution):
    """Эндпоинт Seedance 2.0 нужного уровня и разрешение, которое он примет:
    fast и mini умеют только 480p и 720p."""
    tier = "mini" if mini_mode else "fast" if fast_mode else ""
    if tier and resolution in ("1080p", "4k"):
        print(f"[fal] уровень {tier} Seedance 2.0 поддерживает максимум 720p — "
              f"понижаю разрешение с {resolution}")
        resolution = "720p"
    middle = f"{tier}/" if tier else ""
    return f"bytedance/seedance-2.0/{middle}{kind}", resolution


def _sd20_output_args(args, endpoint, bitrate_mode, codec):
    if bitrate_mode and bitrate_mode != "standard" and "/mini/" not in endpoint:
        args["bitrate_mode"] = bitrate_mode
    if codec and codec != "auto":
        args["codec"] = codec


class Seedance2TextToVideo:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (_SD20_RES, {"default": "720p"}),
                "duration": (DURATIONS_20, {"default": "auto"}),
                "aspect_ratio": (ASPECTS_20, {"default": "16:9"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
                "fast_mode": ("BOOLEAN", {"default": False}),
            },
            "optional": {
                "seed": _SD_SEED20_INPUT,
                "duration_override": DURATION_OVERRIDE_INPUT,
                "mini_mode": _SD20_MINI_INPUT,
                "bitrate_mode": _SD20_BITRATE_INPUT,
                "codec": _SD_CODEC_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution, duration, aspect_ratio,
                 generate_audio, fast_mode, duration_override=0.0, seed=-1,
                 mini_mode=False, bitrate_mode="standard", codec="auto"):
        _require_deps()
        endpoint, resolution = _sd20_endpoint(
            "text-to-video", fast_mode, mini_mode, resolution)
        args = {
            "prompt": prompt,
            "resolution": resolution,
            "duration": _duration_value(duration, duration_override, 4, 15),
            "aspect_ratio": aspect_ratio,
            "generate_audio": generate_audio,
        }
        _sd20_output_args(args, endpoint, bitrate_mode, codec)
        _seed_arg(args, seed)
        return _finish(_run(endpoint, args), "seedance2_t2v")


class Seedance2ImageToVideo:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (_SD20_RES, {"default": "720p"}),
                "duration": (DURATIONS_20, {"default": "auto"}),
                "aspect_ratio": (ASPECTS_20, {"default": "auto"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
                "fast_mode": ("BOOLEAN", {"default": False}),
            },
            "optional": {
                "end_image": ("IMAGE",),
                "seed": _SD_SEED20_INPUT,
                "duration_override": DURATION_OVERRIDE_INPUT,
                "mini_mode": _SD20_MINI_INPUT,
                "bitrate_mode": _SD20_BITRATE_INPUT,
                "codec": _SD_CODEC_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, image, prompt, resolution, duration, aspect_ratio,
                 generate_audio, fast_mode, end_image=None,
                 duration_override=0.0, seed=-1,
                 mini_mode=False, bitrate_mode="standard", codec="auto"):
        _require_deps()
        endpoint, resolution = _sd20_endpoint(
            "image-to-video", fast_mode, mini_mode, resolution)
        args = {
            "prompt": prompt,
            "image_url": _upload_image_input(image, 1)[0],
            "resolution": resolution,
            "duration": _duration_value(duration, duration_override, 4, 15),
            "aspect_ratio": aspect_ratio,
            "generate_audio": generate_audio,
        }
        if end_image is not None:
            args["end_image_url"] = _upload_image_input(end_image, 1)[0]
        _sd20_output_args(args, endpoint, bitrate_mode, codec)
        _seed_arg(args, seed)
        return _finish(_run(endpoint, args), "seedance2_i2v")


class Seedance2ReferenceToVideo:
    """Мультимодальный режим: до 9 референс-картинок (@Image1, @Image2 ... в промпте),
    до 3 референс-видео и до 3 аудио.

    Картинки — входы image_1..image_4 (IMAGE, батч учитывается целиком) и/или
    список URL в image_urls. Видео — входы video_1..video_3 (VIDEO, нативная нода
    Load Video) и/или пути/URL в video_refs. Аудио — входы audio_1..audio_3 (AUDIO)
    и/или пути/URL в audio_refs. Нумерация @ImageN идёт по порядку: image_1..image_4,
    затем строки image_urls."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (_SD20_RES, {"default": "720p"}),
                "duration": (DURATIONS_20, {"default": "auto"}),
                "aspect_ratio": (ASPECTS_20, {"default": "auto"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "video_1": ("VIDEO",),
                "video_2": ("VIDEO",),
                "video_3": ("VIDEO",),
                "audio_1": ("AUDIO",),
                "audio_2": ("AUDIO",),
                "audio_3": ("AUDIO",),
                "image_urls": ("STRING", {"multiline": True, "default": ""}),
                "video_refs": ("STRING", {"multiline": True, "default": ""}),
                "audio_refs": ("STRING", {"multiline": True, "default": ""}),
                "seed": _SD_SEED20_INPUT,
                "duration_override": DURATION_OVERRIDE_INPUT,
                # в конце списка, чтобы не сдвигать виджеты сохранённых нод
                "fast_mode": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Fast-тир: ~$0.24/с вместо ~$0.30/с, быстрее, "
                               "но максимум 720p"}),
                "mini_mode": _SD20_MINI_INPUT,
                "bitrate_mode": _SD20_BITRATE_INPUT,
                "codec": _SD_CODEC_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution, duration, aspect_ratio, generate_audio,
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="",
                 duration_override=0.0, seed=-1, fast_mode=False,
                 mini_mode=False, bitrate_mode="standard", codec="auto"):
        _require_deps()
        endpoint, resolution = _sd20_endpoint(
            "reference-to-video", fast_mode, mini_mode, resolution)

        img_urls = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(img_urls) < 9:
                img_urls += _upload_image_input(img, 9 - len(img_urls))
        img_urls += _resolve_media_list(image_urls, 9 - len(img_urls))

        vid_urls, vid_total = [], 0.0
        for i, vid in enumerate((video_1, video_2, video_3), 1):
            if vid is not None and len(vid_urls) < 3:
                url, d, _, _ = _upload_video_input(vid, label=f"video_{i}")
                if d:
                    vid_total += d
                vid_urls.append(url)
        if vid_total > 15.0:
            raise RuntimeError(
                f"Суммарная длительность референс-видео {vid_total:.1f} с — "
                f"больше лимита fal (2–15 с суммарно). Подрежь ролики."
            )
        vid_urls += _resolve_media_list(video_refs, 3 - len(vid_urls))

        aud_urls = []
        for aud in (audio_1, audio_2, audio_3):
            if aud is not None and len(aud_urls) < 3:
                aud_urls.append(_upload_audio_input(aud))
        aud_urls += _resolve_media_list(audio_refs, 3 - len(aud_urls))

        args = {
            "prompt": prompt,
            "resolution": resolution,
            "duration": _duration_value(duration, duration_override, 4, 15),
            "aspect_ratio": aspect_ratio,
            "generate_audio": generate_audio,
        }
        if img_urls:
            args["image_urls"] = img_urls
        if vid_urls:
            args["video_urls"] = vid_urls
        if aud_urls:
            args["audio_urls"] = aud_urls
        _sd20_output_args(args, endpoint, bitrate_mode, codec)
        _seed_arg(args, seed)
        # с видео-референсом fal считает вход вместе с выходом по сниженному тарифу
        return _finish(_run(endpoint, args, extra_seconds=vid_total,
                            has_video=bool(vid_urls)), "seedance2_ref")


# ---------------------------------------------------------------------------
# GPT Image 2 (OpenAI через fal)
# ---------------------------------------------------------------------------

GPT_IMAGE_SIZES = ["auto", "square_hd", "square", "portrait_4_3", "portrait_16_9",
                   "landscape_4_3", "landscape_16_9"]
GPT_QUALITY = ["high", "auto", "low", "medium"]


def _gpt_image_size(image_size, custom_width, custom_height):
    if custom_width > 0 and custom_height > 0:
        return {"width": custom_width, "height": custom_height}
    return image_size


def _mask_to_url(mask):
    """MASK ComfyUI (B,H,W, 1=редактируемая область) -> RGBA PNG,
    где редактируемая область прозрачна (конвенция OpenAI)."""
    arr = mask.cpu().numpy() if hasattr(mask, "cpu") else np.asarray(mask)
    if arr.ndim == 3:
        arr = arr[0]
    alpha = ((1.0 - np.clip(arr, 0, 1)) * 255).astype(np.uint8)
    h, w = alpha.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., 3] = alpha
    return _upload_pil(Image.fromarray(rgba, mode="RGBA"))


def _download_bytes(url, attempts=5):
    """Скачивает URL с повтором на таймаутах/обрывах CDN fal."""
    import time
    last = None
    for i in range(attempts):
        try:
            resp = requests.get(url, timeout=(15, 120), stream=True)
            resp.raise_for_status()
            return resp.content
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError) as e:
            last = e
            wait = min(20, 3 * (i + 1))
            print(f"[fal] сбой загрузки результата ({type(e).__name__}), "
                  f"повтор {i + 1}/{attempts} через {wait} с")
            time.sleep(wait)
    raise last


def _download_images_as_tensor(urls):
    """Скачивает картинки и собирает IMAGE-батч ComfyUI. Если CDN fal не
    отдаёт файл после повторов — ошибка со ссылками, чтобы забрать вручную
    (результат уже сгенерирован и оплачен)."""
    import torch
    pils = []
    for u in urls:
        try:
            data = _download_bytes(u)
        except Exception as e:
            raise RuntimeError(
                "Результат сгенерирован, но не скачался с CDN fal "
                f"({type(e).__name__}). Файлы доступны по ссылкам (выход "
                f"image_urls / открой в браузере):\n  " + "\n  ".join(urls)
            ) from e
        pils.append(Image.open(io.BytesIO(data)).convert("RGB"))
    base = pils[0].size
    arrs = []
    for p in pils:
        if p.size != base:
            p = p.resize(base, Image.LANCZOS)
        arrs.append(np.asarray(p).astype(np.float32) / 255.0)
    return torch.from_numpy(np.stack(arrs))


def _run_gpt_image(endpoint, args):
    print(f"[fal {endpoint}] ориентировочная стоимость: {_gpt_cost_text(args)}")
    result = _run_request(endpoint, args, est_seconds=45 * args.get("num_images", 1))
    urls = [img["url"] for img in (result or {}).get("images", []) if img.get("url")]
    if not urls:
        raise RuntimeError(f"fal не вернул изображения: {result}")
    return _download_images_as_tensor(urls), "\n".join(urls)


class GPTImage2TextToImage:
    """Универсальная нода GPT Image 2. Без подключённых картинок — чистый
    text-to-image. Если подключены image_1..image_4 / mask / extra_image_urls —
    нода автоматически использует edit-эндпоинт (референсы + инпейнт)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (GPT_IMAGE_SIZES, {"default": "landscape_4_3"}),
                "quality": (GPT_QUALITY, {"default": "high"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "mask": ("MASK",),
                # порядок виджетов: custom_* раньше extra_image_urls, чтобы
                # старые ноды на канвасе не ловили сдвиг значений
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/GPT Image"

    def generate(self, prompt, image_size, quality, num_images,
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 mask=None, extra_image_urls="",
                 custom_width=0, custom_height=0):
        _require_deps()
        urls = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, 16 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 16 - len(urls))

        args = {
            "prompt": prompt,
            "image_size": _gpt_image_size(image_size, custom_width, custom_height),
            "quality": quality,
            "num_images": num_images,
            "output_format": "png",
        }
        if urls:  # есть референсы -> edit-эндпоинт
            args["image_urls"] = urls
            if mask is not None:
                args["mask_url"] = _mask_to_url(mask)
            return _run_gpt_image("openai/gpt-image-2/edit", args)
        if mask is not None:
            raise RuntimeError(
                "Маска подключена, но нет ни одной картинки: для инпейнта "
                "подключи изображение в image_1."
            )
        return _run_gpt_image("openai/gpt-image-2", args)


class GPTImage2Edit:
    """Редактирование/композиция: до 4 картинок сокетами + список URL,
    опциональная маска (белое = область, которую нужно изменить)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_1": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (GPT_IMAGE_SIZES, {"default": "auto"}),
                "quality": (GPT_QUALITY, {"default": "high"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "mask": ("MASK",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/GPT Image"

    def generate(self, image_1, prompt, image_size, quality, num_images,
                 image_2=None, image_3=None, image_4=None, mask=None,
                 extra_image_urls="", custom_width=0, custom_height=0):
        _require_deps()
        urls = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, 16 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 16 - len(urls))

        args = {
            "prompt": prompt,
            "image_urls": urls,
            "image_size": _gpt_image_size(image_size, custom_width, custom_height),
            "quality": quality,
            "num_images": num_images,
            "output_format": "png",
        }
        if mask is not None:
            args["mask_url"] = _mask_to_url(mask)
        return _run_gpt_image("openai/gpt-image-2/edit", args)


# ---------------------------------------------------------------------------
# Ideogram — вспомогательные маски
# ---------------------------------------------------------------------------

_IDEOGRAM_RATE = {"TURBO": 0.03, "BALANCED": 0.06, "QUALITY": 0.10}  # $ за МП


def _mask_to_bw_url(mask):
    """MASK ComfyUI (B,H,W, 1=зона правки) -> ч/б RGB PNG, белое = править."""
    arr = mask.cpu().numpy() if hasattr(mask, "cpu") else np.asarray(mask)
    if arr.ndim == 3:
        arr = arr[0]
    g = (np.clip(arr, 0, 1) * 255).astype(np.uint8)
    rgb = np.stack([g, g, g], axis=-1)
    return _upload_pil(Image.fromarray(rgb, mode="RGB"))


# ---------------------------------------------------------------------------
# Ideogram 4.6 — t2i и edit с референсами
# ---------------------------------------------------------------------------

_IDEO46_QUALITY = ["medium", "high", "low", "very_low"]
# $ за картинку: ≤2K (до 4 194 304 px) и >2K; у edit уровень high дороже
_IDEO46_PRICE = {"very_low": (0.008, None), "low": (0.03, 0.06),
                 "medium": (0.06, 0.12), "high": (0.10, 0.20)}
_IDEO46_EDIT_HIGH = (0.22, 0.60)


def _ideogram46_mask_url(mask):
    """MASK ComfyUI (1 = зона правки) -> ч/б PNG для Ideogram 4.6:
    у него наоборот — чёрное = править, белое = сохранить."""
    arr = mask.cpu().numpy() if hasattr(mask, "cpu") else np.asarray(mask)
    if arr.ndim == 3:
        arr = arr[0]
    g = ((1.0 - np.clip(arr, 0, 1)) * 255).astype(np.uint8)
    rgb = np.stack([g, g, g], axis=-1)
    return _upload_pil(Image.fromarray(rgb, mode="RGB"))


def _ideogram46_cost(quality, big, editing, num_images):
    if editing and quality == "high":
        per = _IDEO46_EDIT_HIGH[1 if big else 0]
    else:
        pair = _IDEO46_PRICE.get(quality, (0.06, 0.12))
        per = (pair[1] if big and pair[1] else pair[0])
    return per * num_images


class Ideogram46:
    """Ideogram 4.6 через fal — сильная типографика. Без картинок —
    text-to-image; с image — edit: источник + до 4 референсов
    (reference_1..4 / reference_urls, с маской — до 3). Если image не
    подключён, а референсы есть — источником автоматически становится
    первый референс (fal требует image_url для edit).

    Маска: белое в ComfyUI = зона правки (нода сама инвертирует под fal).
    edit_precision = high — точечная правка с восстановлением нетронутых
    пикселей (дороже: $0.22 за ≤2K, $0.60 за >2K); context_window = auto
    выбирает область правки сам. Прозрачный фон и свои размеры — только
    regular без маски. very_low ограничен 2K."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "quality": (_IDEO46_QUALITY, {"default": "medium"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 8}),
                "image_size": (["auto", "square_hd", "square", "portrait_4_3",
                                "portrait_16_9", "landscape_4_3", "landscape_16_9"],
                               {"default": "auto", "tooltip":
                                  "auto: ~2K в t2i, геометрия источника в edit"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "источник для edit"}),
                "mask": ("MASK", {"tooltip": "белое = зона правки (инвертируется под fal)"}),
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "edit_precision": (["regular", "high"], {"default": "regular"}),
                "context_window": (["none", "auto"], {
                    "default": "none",
                    "tooltip": "только high: auto — модель сама выбирает область правки"}),
                "background": (["auto", "transparent", "opaque"], {
                    "default": "auto",
                    "tooltip": "transparent — только regular без маски"}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": False, "tooltip":
                                                        "выкл: промпт идёт как есть, без LLM-переписывания"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Ideogram"

    def generate(self, prompt, quality="medium", num_images=1, image_size="auto",
                 images_batch=None, image=None, mask=None, reference_1=None, reference_2=None,
                 reference_3=None, reference_4=None, reference_urls="",
                 edit_precision="regular", context_window="none",
                 background="auto", custom_width=0, custom_height=0,
                 enable_prompt_expansion=False, seed=-1):
        _require_deps()
        custom = custom_width > 0 and custom_height > 0
        px = custom_width * custom_height if custom else 1024 * 1024
        if quality == "very_low" and custom and px > 2048 * 2048:
            raise RuntimeError(
                "Ideogram 4.6: very_low ограничен 2K — уменьши размер или "
                "подними quality.")
        args = {
            "prompt": prompt,
            "quality": quality,
            "num_images": num_images,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
        }
        _seed_arg(args, seed)

        # референсы собираем заранее: без image первый станет источником
        refs = (_upload_image_input(images_batch, 4)
                if images_batch is not None else [])
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(refs) < 5:
                refs += _upload_image_input(r, 5 - len(refs))
        refs += _resolve_media_list(reference_urls, 5 - len(refs))

        if image is None and not refs:
            if mask is not None:
                raise RuntimeError(
                    "Маска подключена, но нет картинки — подключи image.")
            args["image_size"] = ({"width": custom_width, "height": custom_height}
                                  if custom else image_size)
            if background != "auto":
                args["background"] = background
            endpoint = "ideogram/v4.6"
            editing = False
        else:
            editing = True
            if image is not None:
                args["image_url"] = _upload_image_input(image, 1)[0]
            else:
                args["image_url"] = refs.pop(0)
                print("[fal ideogram-4.6] image не подключён — источником взят "
                      "первый референс, остальные ушли в reference_image_urls")
            max_refs = 3 if mask is not None else 4
            if len(refs) > max_refs:
                raise RuntimeError(
                    f"Ideogram 4.6 edit: референсов {len(refs)} — максимум "
                    f"{max_refs}" + (" с маской" if mask is not None else "") + ".")
            if refs:
                args["reference_image_urls"] = refs
            if mask is not None:
                args["mask_url"] = _ideogram46_mask_url(mask)
            if edit_precision == "high":
                args["edit_precision"] = "high"
                if context_window != "none":
                    args["context_window"] = context_window
                if background != "auto":
                    raise RuntimeError(
                        "background у Ideogram 4.6 работает только с regular — "
                        "выключи его или смени edit_precision.")
            elif context_window != "none":
                print("[fal ideogram-4.6] context_window только для high — игнорирую")
            # свои размеры и пресеты — только regular без маски
            if mask is None and edit_precision == "regular":
                if custom:
                    args["image_size"] = {"width": custom_width, "height": custom_height}
                elif image_size != "auto":
                    args["image_size"] = image_size
                if background != "auto":
                    args["background"] = background
            elif custom or image_size != "auto":
                print("[fal ideogram-4.6] с маской/high размер берётся из "
                      "источника — image_size игнорирую")
            endpoint = "ideogram/v4.6/edit"

        big = custom and px > 4194304
        cost = _ideogram46_cost(quality, big, editing, num_images)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.3f} "
              f"({num_images} шт, {quality}{' >2K' if big else ''})")
        result = _run_request(endpoint, args, est_seconds=20 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}")
        images, alpha = _download_images_rgba(img_urls)
        return images, alpha, "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Seedream 5.0 Pro (ByteDance)
# ---------------------------------------------------------------------------

SEEDREAM_SIZES = ["auto_2K", "auto_1K", "square_hd", "square",
                  "portrait_4_3", "portrait_16_9", "landscape_4_3",
                  "landscape_16_9"]


def _seedream_cost(size, cw, ch, num_images, n_inputs=0):
    """Seedream 5 Pro: ≤1536² — $0.0675, до 2048² — $0.135; edit +$0.0045/вход."""
    if cw > 0 and ch > 0:
        big = cw * ch > 1536 * 1536
    else:
        big = size == "auto_2K"
    per = (0.135 if big else 0.0675) + 0.0045 * n_inputs
    return per * num_images


class SeedreamV5Pro:
    """Seedream 5.0 Pro (ByteDance) через fal. Без картинок — text-to-image,
    с подключёнными image_1..image_4 / extra_image_urls — edit (до 10 референсов)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (SEEDREAM_SIZES, {"default": "auto_2K"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Seedream"

    def generate(self, prompt, image_size, num_images, images_batch=None, image_1=None, image_2=None,
                 image_3=None, image_4=None, custom_width=0, custom_height=0,
                 seed=-1, extra_image_urls=""):
        _require_deps()
        urls = (_upload_image_input(images_batch, 10)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 10:
                urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 10 - len(urls))

        size = ({"width": custom_width, "height": custom_height}
                if custom_width > 0 and custom_height > 0 else image_size)
        args = {
            "prompt": prompt,
            "image_size": size,
            "num_images": num_images,
            "output_format": "png",
        }
        _seed_arg(args, seed)
        if urls:
            args["image_urls"] = urls
            endpoint = "bytedance/seedream/v5/pro/edit"
        else:
            endpoint = "bytedance/seedream/v5/pro/text-to-image"
        cost = _seedream_cost(image_size, custom_width, custom_height,
                              num_images, len(urls))
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.3f} "
              f"({num_images} шт, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=25 * num_images)
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Seedream 5.5 (ByteDance)
# ---------------------------------------------------------------------------

SEEDREAM55_SIZES = ["auto_2K", "auto_1.5K", "auto_1K", "square_hd", "square",
                    "portrait_4_3", "portrait_16_9", "landscape_4_3",
                    "landscape_16_9"]
_SEEDREAM55_MIN_PX, _SEEDREAM55_MAX_PX = 921600, 8294400
_SEEDREAM55_AUTO_PX = {"auto_1K": 1024 * 1024, "auto_1.5K": 1536 * 1536,
                       "auto_2K": 2048 * 2048}


def _seedream55_rate(px):
    """$ за выход: ≤2 601 123 px — $0.03, ≤4 624 220 — $0.0525, иначе $0.1185."""
    if px <= 2601123:
        return 0.03
    if px <= 4624220:
        return 0.0525
    return 0.1185


def _seedream55_cost(size, cw, ch, num_images, n_inputs=0):
    """Seedream 5.5: цена по площади выхода; edit +$0.012 за вход на каждый выход."""
    px = cw * ch if cw > 0 and ch > 0 else _SEEDREAM55_AUTO_PX.get(size, 1024 * 1024)
    return (_seedream55_rate(px) + 0.012 * n_inputs) * num_images


class SeedreamV55:
    """Seedream 5.5 (ByteDance) через fal. Без картинок — text-to-image,
    с подключёнными image_1..image_4 / extra_image_urls — edit (до 10 референсов).

    Новое по сравнению с 5.0 Pro: уровень auto_1.5K, прозрачный фон
    (background = transparent, только png) и заметно ниже цена — $0.03 за 1K/1.5K,
    $0.0525 за 2K, $0.1185 за 4K. Альфа-канал приходит отдельным выходом alpha
    (1 = прозрачно), как у Load Image. Seed у эндпоинта нет."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (SEEDREAM55_SIZES, {"default": "auto_2K"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 6}),
                "background": (["auto", "opaque", "transparent"], {
                    "default": "auto",
                    "tooltip": "transparent — прозрачный фон (RGBA), "
                               "требует output_format = png"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 3840, "step": 8}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 3840, "step": 8}),
                "output_format": (["png", "jpeg"], {"default": "png"}),
                "watermark": ("BOOLEAN", {"default": False, "tooltip":
                                            "видимый водяной знак провайдера"}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Seedream"

    def generate(self, prompt, image_size, num_images, background="auto",
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 custom_width=0, custom_height=0, output_format="png",
                 watermark=False, extra_image_urls=""):
        _require_deps()
        if custom_width > 0 and custom_height > 0:
            px = custom_width * custom_height
            ar = custom_width / custom_height
            if not (_SEEDREAM55_MIN_PX <= px <= _SEEDREAM55_MAX_PX):
                raise RuntimeError(
                    f"Размер {custom_width}x{custom_height} ({px} px) вне лимитов "
                    f"Seedream 5.5: нужно от {_SEEDREAM55_MIN_PX} до "
                    f"{_SEEDREAM55_MAX_PX} px (например 1024x1024…3840x2160).")
            if not (1 / 16 <= ar <= 16):
                raise RuntimeError(
                    f"Отношение сторон {custom_width}:{custom_height} вне лимитов "
                    f"Seedream 5.5: допустимо от 1:16 до 16:1.")

        urls = (_upload_image_input(images_batch, 10)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 10:
                urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 10 - len(urls))

        if background == "transparent" and output_format != "png":
            print("[fal seedream-5.5] прозрачный фон требует png — "
                  "переключаю формат выхода на png")
            output_format = "png"

        size = ({"width": custom_width, "height": custom_height}
                if custom_width > 0 and custom_height > 0 else image_size)
        args = {
            "prompt": prompt,
            "image_size": size,
            "num_images": num_images,
            "output_format": output_format,
        }
        if background != "auto":
            args["background"] = background
        if watermark:
            args["watermark"] = True
        if urls:
            args["image_urls"] = urls
            endpoint = "bytedance/seedream/v5.5/edit"
        else:
            endpoint = "bytedance/seedream/v5.5/text-to-image"
        cost = _seedream55_cost(image_size, custom_width, custom_height,
                                num_images, len(urls))
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.3f} "
              f"({num_images} шт, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=25 * num_images)
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        images, alpha = _download_images_rgba(img_urls)
        return images, alpha, "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Qwen Image Max (Alibaba)
# ---------------------------------------------------------------------------

QWEN_SIZES = ["square_hd", "square", "portrait_4_3", "portrait_16_9",
              "landscape_4_3", "landscape_16_9"]


class QwenImageMax:
    """DEPRECATED: эндпоинт qwen-image-max снят с fal — нода автоматически
    перенаправляет запросы на alibaba/qwen-image-3 (тарифы $0.04/$0.075).
    Для новых воркфлоу используй ноду Qwen Image 3.
    Без картинок — text-to-image, с image_1..image_3 — edit."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (QWEN_SIZES, {"default": "landscape_16_9"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
                "enable_prompt_expansion": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "LLM-дораскрытие промпта на стороне Qwen"}),
            },
            "optional": {
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Qwen"

    def generate(self, prompt, image_size, num_images, enable_prompt_expansion,
                 image_1=None, image_2=None, image_3=None, negative_prompt="",
                 seed=-1, custom_width=0, custom_height=0, extra_image_urls=""):
        _require_deps()
        urls = []
        for img in (image_1, image_2, image_3):
            if img is not None and len(urls) < 3:
                urls += _upload_image_input(img, 3 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 3 - len(urls))

        size = ({"width": custom_width, "height": custom_height}
                if custom_width > 0 and custom_height > 0 else image_size)
        if custom_width > 0 and custom_height > 0 \
                and custom_width * custom_height > 2048 * 2048:
            raise RuntimeError(
                f"Qwen Image 3: размер {custom_width}x{custom_height} больше "
                f"лимита 2048x2048 px — уменьши кастомный размер.")
        args = {
            "prompt": prompt[:5000],
            "image_size": size,
            "num_images": num_images,
            "enable_prompt_expansion": enable_prompt_expansion,
            "output_format": "png",
        }
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt[:500]
        _seed_arg(args, seed)

        if urls:
            args["image_urls"] = urls
            endpoint = "alibaba/qwen-image-3/edit"
        else:
            endpoint = "alibaba/qwen-image-3/text-to-image"
        print("[fal] ВНИМАНИЕ: эндпоинт qwen-image-max снят с fal — нода "
              "перенаправлена на alibaba/qwen-image-3 (обнови воркфлоу на "
              "ноду Qwen Image 3)")
        px = (custom_width * custom_height if custom_width > 0 and custom_height > 0
              else _PRESET_PX.get(image_size, 1024 * 1024))
        per = _QWEN3_PRICE_2K if px > 1536 * 1536 else _QWEN3_PRICE_1K
        print(f"[fal {endpoint}] ориентировочная стоимость: "
              f"~${per * num_images:.3f} ({num_images} шт)")
        result = _run_request(endpoint, args, est_seconds=30 * num_images)
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Qwen Image 3 (Alibaba)
# ---------------------------------------------------------------------------

_QWEN3_PRICE_1K, _QWEN3_PRICE_2K = 0.04, 0.075


class QwenImage3:
    """Qwen Image 3 (Alibaba) через fal. Без картинок — text-to-image,
    с image_1..image_3 / extra_image_urls — edit (1–3 референса, порядок
    важен: ссылайся в промпте как image 1, image 2, image 3).
    Промпт до 5000 символов, китайский и английский. Цена: $0.04 за 1K,
    $0.075 за 2K. image_size = auto — размер выбирает модель."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (["auto"] + QWEN_SIZES, {"default": "square_hd"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 6}),
                "enable_prompt_expansion": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "LLM-дораскрытие промпта на стороне Qwen"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Qwen"

    def generate(self, prompt, image_size="square_hd", num_images=1,
                 enable_prompt_expansion=False, images_batch=None, image_1=None, image_2=None,
                 image_3=None, extra_image_urls="", negative_prompt="",
                 custom_width=0, custom_height=0, output_format="png", seed=-1):
        _require_deps()
        urls = (_upload_image_input(images_batch, 3)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3):
            if img is not None and len(urls) < 3:
                urls += _upload_image_input(img, 3 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 3 - len(urls))

        if custom_width > 0 and custom_height > 0:
            px = custom_width * custom_height
            if not (512 * 512 <= px <= 2048 * 2048):
                raise RuntimeError(
                    f"Qwen Image 3: размер {custom_width}x{custom_height} — сумма "
                    f"пикселей должна быть от 512x512 до 2048x2048.")
            size = {"width": custom_width, "height": custom_height}
        else:
            size = image_size
            px = _PRESET_PX.get(image_size, 1024 * 1024)
        args = {
            "prompt": prompt[:5000],
            "num_images": num_images,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "output_format": output_format,
        }
        if size != "auto":
            args["image_size"] = size
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt[:500]
        _seed_arg(args, seed)
        if urls:
            args["image_urls"] = urls
            endpoint = "alibaba/qwen-image-3/edit"
        else:
            endpoint = "alibaba/qwen-image-3/text-to-image"
        per = _QWEN3_PRICE_2K if px > 1536 * 1536 else _QWEN3_PRICE_1K
        print(f"[fal {endpoint}] ориентировочная стоимость: "
              f"~${per * num_images:.3f} ({num_images} шт, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=30 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Nano Banana (Google) — Edit
# ---------------------------------------------------------------------------

NB_MODELS = {
    "nano-banana-2": "fal-ai/nano-banana-2/edit",
    "nano-banana-pro": "fal-ai/nano-banana-pro/edit",
    "nano-banana-2.1": "google/nano-banana-2.1/edit",
}
NB_ASPECTS = ["auto", "21:9", "16:9", "3:2", "4:3", "5:4", "1:1",
              "4:5", "3:4", "2:3", "9:16"]
NB_RESOLUTIONS = ["1K", "0.5K", "2K", "4K"]

# $ за изображение: базовая цена и множители по разрешению
_NB_PRICE = {
    "nano-banana-2": {"0.5K": 0.06, "1K": 0.08, "2K": 0.12, "4K": 0.16},
    "nano-banana-pro": {"0.5K": 0.15, "1K": 0.15, "2K": 0.15, "4K": 0.30},
}

# Nano Banana 2.1 считается по токенам Google: $ за 1M токенов и токены
# выходной картинки по разрешению (входная картинка ~1120 токенов)
_NB21_IN, _NB21_OUT_IMAGE = 1.764, 35.294
_NB21_IMAGE_TOKENS = {"1K": 1120, "2K": 1680, "4K": 3780}


def _nb21_cost(resolution, n_inputs, num_images):
    """Без токенов размышления и веб-поиска; prompt ~100 токенов."""
    per = (_NB21_IMAGE_TOKENS.get(resolution, 1120) * _NB21_OUT_IMAGE
           + (n_inputs * 1120 + 100) * _NB21_IN) / 1e6
    return per * num_images


class NanoBananaEdit:
    """Редактирование/композиция картинок моделями Google Nano Banana 2 /
    2.1 / Pro через fal. До 4 референсов сокетами + список URL.
    В промпте можно ссылаться на референсы по порядку подачи."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_1": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "model": (list(NB_MODELS), {"default": "nano-banana-2"}),
                "resolution": (NB_RESOLUTIONS, {"default": "1K"}),
                "aspect_ratio": (NB_ASPECTS, {"default": "auto"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "system_prompt": ("STRING", {"multiline": True, "default": ""}),
                "thinking_level": (["off", "minimal", "medium", "high"], {
                    "default": "off",
                    "tooltip": "nano-banana-2: minimal/high, medium = high, "
                               "high +$0.002/запрос. nano-banana-2.1 думает "
                               "всегда: off = дефолт fal (medium), размышления "
                               "оплачиваются токенами. Pro: не используется"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "description")
    FUNCTION = "generate"
    CATEGORY = "fal/Nano Banana"

    def generate(self, image_1, prompt, model, resolution, aspect_ratio,
                 num_images, images_batch=None, image_2=None, image_3=None, image_4=None,
                 system_prompt="", thinking_level="off", seed=-1,
                 extra_image_urls=""):
        _require_deps()
        urls = (_upload_image_input(images_batch, 14)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, 14 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 14 - len(urls))

        # 0.5K поддерживает только nano-banana-2
        if model != "nano-banana-2" and resolution == "0.5K":
            print(f"[fal {model}] 0.5K не поддерживается — генерирую 1K")
            resolution = "1K"

        args = {
            "prompt": prompt,
            "image_urls": urls,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "num_images": num_images,
            "output_format": "png",
        }
        if system_prompt.strip():
            args["system_prompt"] = system_prompt
        if model == "nano-banana-2" and thinking_level != "off":
            # у 2 только minimal/high
            args["thinking_level"] = "high" if thinking_level == "medium" else thinking_level
        elif model == "nano-banana-2.1" and thinking_level != "off":
            args["thinking_level"] = thinking_level
        _seed_arg(args, seed)

        endpoint = NB_MODELS[model]
        if model == "nano-banana-2.1":
            price = _nb21_cost(resolution, len(urls), num_images)
            print(f"[fal {endpoint}] ориентировочная стоимость: ~${price:.3f} "
                  f"({num_images} шт, {resolution}, входов {len(urls)}) "
                  f"+ токены размышления")
        else:
            price = _NB_PRICE[model].get(resolution, 0.08) * num_images
            print(f"[fal {endpoint}] ориентировочная стоимость: ~${price:.2f} "
                  f"({num_images} шт, {resolution})")
        result = _run_request(endpoint, args, est_seconds=30 * num_images)
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        tensor = _download_images_as_tensor(img_urls)
        return (tensor, "\n".join(img_urls),
                (result or {}).get("description", "") or "")


# ---------------------------------------------------------------------------
# Bria Fibo 2.0 — Edit
# ---------------------------------------------------------------------------

FIBO2_ASPECTS = ["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3",
                 "16:10", "10:16", "21:9", "9:21", "5:4", "4:5", "2:1", "1:2",
                 "3:1", "1:3", "4:1", "1:4", "5:1", "1:5"]


def _random_seed():
    import random
    return random.randint(0, 2147483647)


class Fibo2Edit:
    """Bria Fibo 2.0 Edit через fal: правка по инструкции, мультиреференс
    до 4 картинок (<image_1>…<image_4> в инструкции) и правка по маске.
    Инструкция разворачивается в VGL — структурированный JSON-промпт; он
    возвращается в выходе vgl, и его можно поправить и подать обратно во
    вход vgl. Маска — только для одной картинки: вне маски пиксели исходника
    сохраняются. Цена $0.04 за картинку."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_1": ("IMAGE",),
                "instruction": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "что изменить; на картинки ссылайся как "
                               "<image_1>, <image_2>. Пусто — правка целиком "
                               "из vgl (там нужен edit_instruction)"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "mask": ("MASK", {
                    "tooltip": "1 = перерисовать. Только с одной картинкой"}),
                "vgl": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "VGL (JSON) из прошлого запуска. С instruction — "
                               "описание первой картинки, от которого пишется "
                               "правка; без неё — правка как есть"}),
                "aspect_ratio": (FIBO2_ASPECTS, {
                    "default": "auto",
                    "tooltip": "auto — как у первой картинки. Одна картинка "
                               "всегда сохраняет своё соотношение"}),
                "seed": ("INT", {
                    "default": -1, "min": -1, "max": 2147483647,
                    "tooltip": "-1 — случайный (у fal по умолчанию всегда 5555)"}),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "vgl")
    FUNCTION = "edit"
    CATEGORY = "fal/Bria"

    def edit(self, image_1, instruction, images_batch=None, image_2=None, image_3=None,
             image_4=None, mask=None, vgl="", aspect_ratio="auto", seed=-1,
             extra_image_urls=""):
        import json
        _require_deps()
        endpoint = "bria/fibo-2/edit"
        vgl_doc = None
        if vgl.strip():
            try:
                vgl_doc = json.loads(vgl)
            except ValueError as e:
                raise RuntimeError(f"vgl — не JSON: {e}") from e
            if not isinstance(vgl_doc, dict):
                raise RuntimeError("vgl должен быть JSON-объектом {...}")
        if not instruction.strip() and not (vgl_doc or {}).get("edit_instruction"):
            raise RuntimeError("Нужна instruction или vgl с edit_instruction")

        images = [i for i in (image_1, image_2, image_3, image_4) if i is not None]
        n_imgs = sum(int(i.shape[0]) for i in images)
        if mask is not None and (n_imgs > 1 or _split_media_refs(extra_image_urls)):
            raise RuntimeError("Маска работает только с одной картинкой")

        urls = (_upload_image_input(images_batch, 4)
                if images_batch is not None else [])
        for img in images:
            urls += _upload_image_input(img, 4 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 4 - len(urls))
        if n_imgs + len(_split_media_refs(extra_image_urls)) > 4:
            print(f"[fal {endpoint}] больше 4 картинок — беру первые 4")

        args = {"image_urls": urls}
        if instruction.strip():
            args["instruction"] = instruction.strip()
        if vgl_doc:
            args["vgl"] = vgl_doc
        if aspect_ratio != "auto":
            args["aspect_ratio"] = aspect_ratio
        if mask is not None:
            h, w = int(image_1.shape[1]), int(image_1.shape[2])
            m = mask if mask.ndim == 3 else mask.unsqueeze(0)
            if tuple(m.shape[1:]) != (h, w):
                import torch.nn.functional as F
                m = F.interpolate(m[:1, None].float(), size=(h, w),
                                  mode="nearest")[:, 0]
            args["mask_url"] = _mask_to_bw_url(m)
        args["seed"] = seed if seed >= 0 else _random_seed()

        print(f"[fal {endpoint}] картинок {len(urls)}"
              + (", с маской" if mask is not None else "")
              + f", seed {args['seed']}, ориентировочная стоимость ~$0.04")
        result = _run_request(endpoint, args, est_seconds=40) or {}
        url = (result.get("image") or {}).get("url") or next(
            (i.get("url") for i in result.get("images") or [] if i.get("url")), None)
        if not url:
            raise RuntimeError(f"fal не вернул изображение: {result}")
        vgl_out = json.dumps(result.get("vgl") or {}, ensure_ascii=False, indent=2)
        return (_download_images_as_tensor([url]), url, vgl_out)


# ---------------------------------------------------------------------------
# FLUX.3 Klein (Black Forest Labs) — Edit
# ---------------------------------------------------------------------------

def _klein_cost(px):
    """Плановая цена fal за картинку по мегапикселям выхода."""
    mp = px / 1e6
    for limit, price in ((0.6, 0.008), (1.1, 0.009), (2.4, 0.011), (4.3, 0.014)):
        if mp <= limit:
            return price
    return 0.036


class Flux3KleinEdit:
    """FLUX.3 Klein Edit (Black Forest Labs) через fal: правка и композиция
    по 1–10 референсам. Промпт — полное описание итоговой картинки с уже
    внесённой правкой; на референсы ссылайся по порядку: the first image,
    the second image. bounding_boxes — необязательная раскладка объектов
    (JSON-список, см. схему fal). Цена плановая: ~$0.009 за 1K."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_1": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (["auto"] + IMG_SIZES, {
                    "default": "auto",
                    "tooltip": "auto — размер единственного референса (до 4 МП) "
                               "или первого из нескольких (до 1 МП)"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096,
                                         "tooltip": ">0 вместе с custom_height "
                                                    "перекрывает image_size"}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096}),
                "enable_prompt_expansion": ("BOOLEAN", {
                    "default": True,
                    "tooltip": "fal дописывает промпт по референсам; выкл — "
                               "промпт идёт как есть"}),
                "bounding_boxes": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "JSON-список боксов: description, label, box "
                               "{x_min,y_min,x_max,y_max} в долях 0–1 и т.д."}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "prompt")
    FUNCTION = "edit"
    CATEGORY = "fal/FLUX"

    def edit(self, image_1, prompt, image_size, num_images, image_2=None,
             image_3=None, image_4=None, extra_image_urls="", custom_width=0,
             custom_height=0, enable_prompt_expansion=True, bounding_boxes="",
             seed=-1, enable_safety_checker=True):
        import json
        _require_deps()
        endpoint = "blackforestlabs/flux-3/klein/edit-image"
        if not prompt.strip():
            raise RuntimeError("Нужен prompt: описание итоговой картинки")
        urls = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 10 - len(urls))

        args = {
            "prompt": prompt,
            "image_urls": urls,
            "num_images": num_images,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_safety_checker": bool(enable_safety_checker),
            "output_format": "png",
        }
        if custom_width > 0 and custom_height > 0:
            args["image_size"] = {"width": custom_width, "height": custom_height}
            px = custom_width * custom_height
        elif image_size != "auto":
            args["image_size"] = image_size
            px = _PRESET_PX.get(image_size, 1024 * 1024)
        else:
            px = int(image_1.shape[1]) * int(image_1.shape[2])
            px = min(px, 4_000_000 if len(urls) == 1 else 1_000_000)
        if bounding_boxes.strip():
            try:
                boxes = json.loads(bounding_boxes)
            except ValueError as e:
                raise RuntimeError(f"bounding_boxes — не JSON: {e}") from e
            args["bounding_boxes"] = boxes if isinstance(boxes, list) else [boxes]
        _seed_arg(args, seed)

        price = _klein_cost(px) * num_images
        print(f"[fal {endpoint}] референсов {len(urls)}, ~{px/1e6:.1f} МП, "
              f"ориентировочная стоимость ~${price:.3f} (плановая цена fal)")
        result = _run_request(endpoint, args, est_seconds=20 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}")
        return (_download_images_as_tensor(img_urls), "\n".join(img_urls),
                result.get("prompt") or "")


# ---------------------------------------------------------------------------
# FLUX 3.1 Image / Fast (Black Forest Labs)
# ---------------------------------------------------------------------------

FLUX31_ASPECTS = ["auto", "21:9", "2:1", "16:9", "3:2", "7:5", "4:3", "5:4",
                  "1:1", "4:5", "3:4", "5:7", "2:3", "9:16", "1:2"]
_FLUX31_PRICE = {"standard": {"1k": 0.03, "2k": 0.06, "4k": 0.28},
                 "fast": {"1k": 0.015, "2k": 0.04, "4k": 0.11}}


class Flux31Image:
    """FLUX 3.1 Image (Black Forest Labs) через fal. Без картинок —
    text-to-image, с image_1..image_4 / extra_image_urls — edit-image
    (до 10 референсов, каждый ≥256 px по стороне). Промпт — полное описание
    итоговой картинки; на референсы ссылайся по порядку: image 1, image 2…

    resolution: 1k / 2k / 4k; цена зависит только от него. tier = fast —
    быстрый уровень вдвое дешевле, для потока. bounding_boxes — раскладка
    объектов (JSON): в t2i — нарисовать в боксе, в edit — keep/move/resize/
    remove объектов с референсов (source_box + target_box)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "fast"], {"default": "standard", "tooltip":
                                                 "fast — быстрее и дешевле, для потока"}),
                "resolution": (["1k", "2k", "4k"], {"default": "1k"}),
                "aspect_ratio": (FLUX31_ASPECTS, {
                    "default": "auto",
                    "tooltip": "auto при edit берётся из первого референса"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "bounding_boxes": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "JSON-список: description, box {x_min,y_min,"
                               "x_max,y_max} в долях 0–1; для edit — "
                               "source_image_index, source_box, target_box"}),
                "enable_prompt_expansion": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "дораскрытие промпта с сохранением ролей референсов"}),
                "output_format": (["png", "jpeg"], {"default": "png"}),
                "safety_tolerance": ("INT", {"default": 2, "min": 0, "max": 4}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/FLUX"

    def generate(self, prompt, tier="standard", resolution="1k",
                 aspect_ratio="auto", images_batch=None, image_1=None, image_2=None,
                 image_3=None, image_4=None, extra_image_urls="",
                 bounding_boxes="", enable_prompt_expansion=False,
                 output_format="png", safety_tolerance=2):
        _require_deps()
        if not prompt.strip():
            raise RuntimeError("FLUX 3.1: нужен prompt — описание итоговой картинки.")
        urls = (_upload_image_input(images_batch, 10)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is None:
                continue
            h, w = int(img.shape[1]), int(img.shape[2])
            if w < 256 or h < 256:
                raise RuntimeError(
                    f"FLUX 3.1: референс {w}x{h} — сторона должна быть не меньше 256 px.")
            urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 10 - len(urls))

        args = {
            "prompt": prompt,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "output_format": output_format,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "safety_tolerance": int(safety_tolerance),
        }
        if bounding_boxes.strip():
            try:
                boxes = json.loads(bounding_boxes)
            except ValueError as e:
                raise RuntimeError(f"bounding_boxes — не JSON: {e}") from e
            args["bounding_boxes"] = boxes if isinstance(boxes, list) else [boxes]
        if urls:
            args["image_urls"] = urls
            kind = "edit-image"
        else:
            kind = "text-to-image"
        endpoint = f"blackforestlabs/flux-3.1/{'fast/' if tier == 'fast' else ''}{kind}"
        per = _FLUX31_PRICE.get(tier, _FLUX31_PRICE["standard"]).get(resolution, 0.03)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per:.3f} "
              f"({resolution}, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=30) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Kling (Kuaishou) — видео
# ---------------------------------------------------------------------------

# model -> (версия, тир, поддержка text-to-video, поддержка нативного аудио)
KLING_MODELS = {
    "2.6 pro": ("v2.6", "pro", False, True),
    "2.1 master": ("v2.1", "master", True, False),
}


class KlingVideo:
    """Kling (Kuaishou) через fal. Без картинки — text-to-video (2.1),
    с подключённой image — image-to-video (+end-кадр). Kling 2.6 Pro —
    только image-to-video, зато с нативным аудио."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "model": (list(KLING_MODELS), {"default": "2.6 pro"}),
                "duration": (["5", "10"], {"default": "5"}),
            },
            "optional": {
                "image": ("IMAGE",),
                "end_image": ("IMAGE",),
                "aspect_ratio": (["16:9", "9:16", "1:1"], {"default": "16:9"}),
                "generate_audio": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Нативное аудио — только Kling 2.6 Pro (цена x2)"}),
                "negative_prompt": ("STRING", {
                    "multiline": True,
                    "default": "blur, distort, and low quality"}),
                "cfg_scale": ("FLOAT", {"default": 0.5, "min": 0.0, "max": 1.0,
                                        "step": 0.05}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Kling"

    def generate(self, prompt, model, duration, image=None, end_image=None,
                 aspect_ratio="16:9", generate_audio=False,
                 negative_prompt="blur, distort, and low quality", cfg_scale=0.5):
        _require_deps()
        ver, tier, t2v_ok, audio_ok = KLING_MODELS[model]
        args = {"prompt": prompt, "duration": duration, "cfg_scale": cfg_scale}
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt

        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["tail_image_url"] = _upload_image_input(end_image, 1)[0]
            if audio_ok and generate_audio:
                args["generate_audio"] = True
            endpoint = f"fal-ai/kling-video/{ver}/{tier}/image-to-video"
        else:
            if not t2v_ok:
                raise RuntimeError(
                    f"Kling {model} работает только в image-to-video — подключи "
                    f"image. Для text-to-video подойдёт 2.1 master.")
            args["aspect_ratio"] = aspect_ratio
            endpoint = f"fal-ai/kling-video/{ver}/{tier}/text-to-video"

        secs = int(duration)
        if ver == "v2.6":  # известный тариф
            per = 0.14 if (audio_ok and generate_audio) else 0.07
            cost = f"~${per * secs:.2f}"
        else:
            cost = "тариф см. на fal"
        print(f"[fal {endpoint}] ориентировочная стоимость: {cost} ({secs} с)")
        result = _run_request(endpoint, args, est_seconds=secs * 30 + 60)
        video = (result or {}).get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "kling")


# ---------------------------------------------------------------------------
# Kling 4.0 (Kuaishou) — видео, референсы и картинки
# ---------------------------------------------------------------------------

KLING4_RES = ["1080p", "720p", "4k"]
KLING4_ASPECTS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
KLING4_TIERS = ["standard", "flash"]

# $ за секунду выхода. С видео-референсами — сниженный тариф, но оплачиваются
# и входные секунды; flash умеет только 720p.
_KLING4_RATE = {"720p": 0.157, "1080p": 0.235, "4k": 0.549}
_KLING4_REF_RATE = {"720p": 0.094, "1080p": 0.141, "4k": 0.329}
_KLING4_HDR_RATE = {"1080p": 0.047, "4k": 0.078}
_KLING4_FLASH_RATE = 0.094
_KLING4_FLASH_VIDEO_RATE = 0.063


def _kling4_check_image(tensor, label="картинка"):
    """Лимиты fal на кадр Kling 4: сторона ≥300 px, отношение сторон 0.4–2.5.
    Проверяем до загрузки — отказ не стоит денег."""
    try:
        h, w = int(tensor.shape[1]), int(tensor.shape[2])
    except Exception:
        return
    if w < 300 or h < 300:
        raise RuntimeError(
            f"Kling 4.0: {label} {w}x{h} — сторона кадра должна быть не меньше 300 px.")
    ar = w / h
    if not (0.4 <= ar <= 2.5):
        raise RuntimeError(
            f"Kling 4.0: {label} {w}x{h} — отношение сторон {ar:.2f} вне "
            f"диапазона 0.4–2.5. Обрежь или дополни кадр.")


def _kling4_video_check(max_dur):
    """check-колбэк для _upload_video_input: лимиты видео-референса Kling 4."""
    def check(label, dur, w, h, fps, size):
        if dur is not None and not (3.0 <= dur <= max_dur + 0.05):
            raise RuntimeError(
                f"Kling 4.0: {label} длится {dur:.2f} с — нужно от 3 до {max_dur} с.")
        if w and h:
            if not (700 <= w <= 4553 and 700 <= h <= 4553):
                raise RuntimeError(
                    f"Kling 4.0: {label} {w}x{h} — сторона кадра должна быть "
                    f"от 700 до 4553 px.")
            ar = w / h
            if not (0.4 <= ar <= 2.5):
                raise RuntimeError(
                    f"Kling 4.0: {label} {w}x{h} — отношение сторон {ar:.2f} "
                    f"вне диапазона 0.4–2.5.")
        if fps is not None and not (23.9 <= fps <= 60.05):
            raise RuntimeError(
                f"Kling 4.0: {label} на {fps:.3f} fps — нужно от 24 до 60 fps "
                f"(23.976 проходит как 24). Подними частоту кадров перекодировкой.")
        if size and size > 300 * 1024 * 1024:
            raise RuntimeError(
                f"Kling 4.0: {label} весит {size / 1e6:.0f} МБ — лимит 300 МБ.")
    return check


def _kling4_multi_prompt(text):
    """JSON-массив сцен [{\"prompt\": ..., \"duration\": 5}, ...] -> (shots, сумма с).
    Пустая строка — None. Длительность ролика при multi_prompt — сумма сцен."""
    text = (text or "").strip()
    if not text:
        return None, 0
    try:
        shots = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "multi_prompt должен быть JSON-массивом сцен, например: "
            '[{"prompt": "крупный план", "duration": 5}, '
            '{"prompt": "общий план", "duration": 5}]'
        ) from e
    if not isinstance(shots, list) or not shots:
        raise RuntimeError("multi_prompt: нужен непустой JSON-массив сцен.")
    total = 0
    for i, s in enumerate(shots, 1):
        if not isinstance(s, dict) or not str(s.get("prompt", "")).strip():
            raise RuntimeError(f"multi_prompt: сцена {i} без prompt.")
        s["prompt"] = str(s["prompt"])[:512]
        d = int(s.get("duration", 5))
        if not (1 <= d <= 30):
            raise RuntimeError(f"multi_prompt: длительность сцены {i} — {d} с, нужно 1–30.")
        s["duration"] = d
        total += d
    return shots, total


def _kling4_elements(text, flash=False):
    """JSON-массив элементов Kling 4 -> (elements, видео-секунды, число видео).
    Элемент — персонаж/объект: frontal_image_url, reference_image_urls (1–3),
    video_url (3–8 с, вместо картинок), voice_id (только standard).
    Локальные пути загружаются в fal storage."""
    text = (text or "").strip()
    if not text:
        return None, 0.0, 0
    try:
        items = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "elements должен быть JSON-массивом, например: "
            '[{"frontal_image_url": "https://.../hero.png", '
            '"reference_image_urls": ["https://.../hero_side.png"]}]'
        ) from e
    if not isinstance(items, list) or not items:
        raise RuntimeError("elements: нужен непустой JSON-массив.")
    if len(items) > 7:
        raise RuntimeError(f"Kling 4.0: элементов {len(items)} — максимум 7.")
    out, vid_secs, n_video = [], 0.0, 0
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise RuntimeError(f"elements: элемент {i} должен быть объектом.")
        el = {}
        frontal = str(it.get("frontal_image_url") or "").strip()
        if frontal:
            el["frontal_image_url"] = _resolve_media_list(frontal, 1)[0]
        refs = it.get("reference_image_urls") or []
        if isinstance(refs, str):
            refs = _split_media_refs(refs)
        if len(refs) > 3:
            raise RuntimeError(f"elements: у элемента {i} {len(refs)} доп. видов — максимум 3.")
        if refs:
            el["reference_image_urls"] = [
                _resolve_media_list(str(r), 1)[0] for r in refs]
        video = str(it.get("video_url") or "").strip()
        if video:
            if video.lower().startswith(("http://", "https://")):
                el["video_url"] = video
            else:
                url, dur, _, _, _ = _upload_video_input_ex(
                    video, label=f"элемент {i}", min_duration=3.0)
                el["video_url"] = url
                if dur:
                    vid_secs += dur
            n_video += 1
        voice = str(it.get("voice_id") or "").strip()
        if voice:
            if flash:
                raise RuntimeError(
                    f"Kling 4.0 Flash не принимает голоса: убери voice_id "
                    f"у элемента {i} или выбери tier = standard.")
            el["voice_id"] = voice
        if not el:
            raise RuntimeError(f"elements: элемент {i} пуст — нужен frontal_image_url или video_url.")
        out.append(el)
    if n_video > 3:
        raise RuntimeError(f"Kling 4.0: видео-элементов {n_video} — максимум 3.")
    return out, vid_secs, n_video


def _kling4_cost(resolution, secs, hdr=False, flash=False, has_video=False,
                 input_secs=0.0, editing=False):
    """Оценка цены Kling 4. Без видео — тариф × выход; с видео — сниженный
    тариф на оплачиваемые секунды (standard: вход+выход, минимум 2×выход;
    flash: выход + max(вход, выход))."""
    if flash:
        if has_video:
            billed = secs + max(input_secs, secs)
            return _KLING4_FLASH_VIDEO_RATE * billed
        return _KLING4_FLASH_RATE * secs
    if has_video:
        billed = max(input_secs + secs, 2 * secs)
        per = _KLING4_REF_RATE.get(resolution, 0.141)
    else:
        billed = secs
        per = _KLING4_RATE.get(resolution, 0.235)
    if hdr and resolution in _KLING4_HDR_RATE:
        per += _KLING4_HDR_RATE[resolution]
    return per * billed


class Kling4Video:
    """Kling 4.0 через fal. Без картинки — text-to-video, с image —
    image-to-video (+end_image и до 8 промежуточных ключевых кадров).

    standard: 3–30 с, 720p/1080p/4K, 10-битный HDR (1080p и 4K, дороже).
    flash: быстрый уровень, только 720p и 3–20 с, без end-кадра и HDR.

    multi_prompt — JSON-массив сцен [{"prompt": ..., "duration": 5}, ...]:
    многосценный ролик, длительность — сумма сцен (виджет duration не действует).
    В промпте сцены ссылаются на кадры как @Image1…"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (KLING4_TIERS, {"default": "standard", "tooltip":
                                          "flash — быстрее и дешевле, только 720p, 3–20 с"}),
                "duration": ("INT", {"default": 5, "min": 3, "max": 30}),
                "resolution": (KLING4_RES, {"default": "1080p"}),
                "aspect_ratio": (KLING4_ASPECTS, {"default": "16:9"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр, только standard"}),
                "middle_images": ("IMAGE", {"tooltip":
                                              "батч до 8 ключевых кадров между первым и последним, только standard"}),
                "hdr": ("BOOLEAN", {"default": False, "tooltip":
                                      "10-битный HDR, только standard 1080p/4K: +$0.047/с (1080p) или +$0.078/с (4K)"}),
                "multi_prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                              'JSON-массив сцен: [{"prompt": "...", "duration": 5}, ...]'}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Kling"

    def generate(self, prompt, tier="standard", duration=5, resolution="1080p",
                 aspect_ratio="16:9", image=None, end_image=None,
                 middle_images=None, hdr=False, multi_prompt=""):
        _require_deps()
        flash = tier == "flash"
        shots, shot_secs = _kling4_multi_prompt(multi_prompt)
        if flash:
            if resolution != "720p":
                print(f"[fal kling-4.0] flash умеет только 720p — понижаю с {resolution}")
                resolution = "720p"
            if duration > 20:
                print(f"[fal kling-4.0] flash: длительность {duration} с зажата до 20 с")
                duration = 20
            if end_image is not None or middle_images is not None:
                raise RuntimeError(
                    "Kling 4.0 Flash не принимает end-кадр и ключевые кадры — "
                    "отключи end_image/middle_images или выбери tier = standard.")
            if hdr:
                print("[fal kling-4.0] flash без HDR — выключаю")
                hdr = False
        if hdr and resolution == "720p":
            print("[fal kling-4.0] HDR только на 1080p и 4K — выключаю")
            hdr = False

        args = {"resolution": resolution}
        if shots:
            args["multi_prompt"] = shots
            secs = shot_secs
            print(f"[fal kling-4.0] multi_prompt: {len(shots)} сцен, сумма {secs} с")
        else:
            if not (prompt or "").strip() and image is None:
                raise RuntimeError("Kling 4.0: нужен prompt или multi_prompt.")
            secs = int(duration)
            args["duration"] = secs
        if prompt.strip():
            args["prompt"] = prompt
        if hdr:
            args["hdr"] = True

        if image is not None:
            _kling4_check_image(image, "первый кадр")
            args["start_image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                _kling4_check_image(end_image, "последний кадр")
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            if middle_images is not None:
                mids = _upload_image_input(middle_images, 8)
                args["middle_image_urls"] = mids
                print(f"[fal kling-4.0] ключевых кадров между первым и последним: {len(mids)}")
            kind = "image-to-video"
        else:
            args["aspect_ratio"] = aspect_ratio
            kind = "text-to-video"
        endpoint = f"kling/v4/{'flash/' if flash else ''}{kind}"

        cost = _kling4_cost(resolution, secs, hdr=hdr, flash=flash)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.2f} "
              f"({secs} с, {resolution}{' HDR' if hdr else ''})")
        result = _run_request(endpoint, args, est_seconds=secs * 30 + 60)
        video = (result or {}).get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "kling4")


class Kling4Reference:
    """Kling 4.0 Reference-to-Video — до 10 картинок и 5 видео-референсов,
    плюс до 7 элементов (персонаж/объект с видами или видео, у standard —
    с голосом). В промпте ссылки @Image1, @Video1, @Element1, @Voice1.

    task = editing (только flash) — правка ролика из source_video по промпту;
    исходник называется @Video1, доп. видео — @Video2… Ролик 3–20 с,
    кадр 700–4553 px. keep_audio сохраняет звук исходника вместо генерации.

    Видео-референсы: standard 3–30 с каждый и ≤30 с суммарно (с видео элементов),
    flash 3–20 с и ≤20 с. Проверяются до загрузки: кадр 700–4553 px,
    отношение сторон 0.4–2.5, 24–60 fps, ≤300 МБ.

    С видео-референсами тариф ниже, но оплачиваются и входные секунды."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                        "ссылки на референсы: @Image1, @Video1, @Element1, @Voice1"}),
                "tier": (KLING4_TIERS, {"default": "standard"}),
                "task": (["reference", "editing"], {"default": "reference", "tooltip":
                                                      "editing — правка исходного ролика, только flash"}),
                "duration": ("INT", {"default": 5, "min": 0, "max": 30, "tooltip":
                                       "0 — для editing взять длительность исходника"}),
                "resolution": (KLING4_RES, {"default": "1080p"}),
                "aspect_ratio": (["auto"] + KLING4_ASPECTS, {"default": "16:9"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "image_urls": ("STRING", {"default": "", "tooltip":
                                            "ссылки или пути, через запятую"}),
                "video_1": ("VIDEO",), "video_2": ("VIDEO",),
                "video_refs": ("STRING", {"default": "", "tooltip":
                                            "ссылки или пути, через запятую"}),
                "source_video": ("VIDEO", {"tooltip":
                                             "исходник для task = editing (только flash)"}),
                "start_image": ("IMAGE", {"tooltip": "первый кадр; входит в лимит картинок"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр, только standard"}),
                "elements": ("STRING", {"multiline": True, "default": "", "tooltip":
                                          'JSON: [{"frontal_image_url": "...", "reference_image_urls": [...], "video_url": "...", "voice_id": "..."}]'}),
                "voice_ids": ("STRING", {"default": "", "tooltip":
                                           "id голосов через запятую (до 3, только standard); создать: fal-ai/kling-video/create-voice"}),
                "keep_audio": ("BOOLEAN", {"default": False, "tooltip":
                                             "сохранить звук первого видео вместо генерации; несовместимо с голосами"}),
                "hdr": ("BOOLEAN", {"default": False}),
                "multi_prompt": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Kling"

    def generate(self, prompt, tier="standard", task="reference", duration=5,
                 resolution="1080p", aspect_ratio="16:9",
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 image_urls="", video_1=None, video_2=None, video_refs="",
                 source_video=None, start_image=None, end_image=None,
                 elements="", voice_ids="", keep_audio=False, hdr=False,
                 multi_prompt=""):
        _require_deps()
        flash = tier == "flash"
        editing = task == "editing"
        if editing and not flash:
            raise RuntimeError(
                "task = editing есть только у Kling 4.0 Flash — выбери tier = flash.")
        if flash:
            if resolution != "720p":
                print(f"[fal kling-4.0] flash умеет только 720p — понижаю с {resolution}")
                resolution = "720p"
            if end_image is not None:
                raise RuntimeError(
                    "Kling 4.0 Flash не принимает end-кадр — отключи end_image "
                    "или выбери tier = standard.")
            if hdr:
                print("[fal kling-4.0] flash без HDR — выключаю")
                hdr = False
        if hdr and resolution == "720p":
            print("[fal kling-4.0] HDR только на 1080p и 4K — выключаю")
            hdr = False

        max_dur = 20 if flash else 30
        check = _kling4_video_check(max_dur)
        els, el_secs, n_el_video = _kling4_elements(elements, flash=flash)

        voices = [v.strip() for v in (voice_ids or "").split(",") if v.strip()]
        if voices:
            if flash:
                raise RuntimeError("Kling 4.0 Flash не принимает voice_ids — убери их или выбери standard.")
            if len(voices) > 3:
                raise RuntimeError(f"Kling 4.0: голосов {len(voices)} — максимум 3 (включая голоса элементов).")
            if keep_audio:
                raise RuntimeError("keep_audio несовместимо с voice_ids — оставь что-то одно.")

        # картинки: сокеты + строки, start/end входят в лимит 10
        img_urls = (_upload_image_input(images_batch, 10)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(img_urls) < 10:
                urls = _upload_image_input(img, 10 - len(img_urls))
                img_urls += urls
        img_urls += _resolve_media_list(image_urls, 10 - len(img_urls))
        start_url = end_url = None
        if start_image is not None:
            _kling4_check_image(start_image, "первый кадр")
            start_url = _upload_image_input(start_image, 1)[0]
        if end_image is not None:
            _kling4_check_image(end_image, "последний кадр")
            end_url = _upload_image_input(end_image, 1)[0]
        n_img_total = len(img_urls) + bool(start_url) + bool(end_url)
        if n_img_total > 10:
            raise RuntimeError(f"Kling 4.0: картинок {n_img_total} (с first/last) — максимум 10.")
        # видео
        vid_urls, vid_secs = [], el_secs
        src_url, src_dur = None, None
        if editing:
            src = source_video if source_video is not None else video_1
            if src is None:
                raise RuntimeError(
                    "task = editing: подключи исходный ролик в source_video (или video_1).")
            src_url, src_dur, _, _, _ = _upload_video_input_ex(
                src, label="исходник", min_duration=3.0, check=check)
            if src_dur:
                vid_secs += src_dur
            extra_sources = ((video_1, video_2) if source_video is not None
                             else (video_2,))
        else:
            extra_sources = (video_1, video_2)
        for i, v in enumerate(extra_sources, 1):
            if v is None or len(vid_urls) >= (4 if editing else 5):
                continue
            url, dur, _, _, _ = _upload_video_input_ex(
                v, label=f"видео {i}", min_duration=3.0, check=check)
            vid_urls.append(url)
            if dur:
                vid_secs += dur
        vid_urls += _resolve_media_list(video_refs, (4 if editing else 5) - len(vid_urls))
        if vid_secs > max_dur + 0.05:
            raise RuntimeError(
                f"Kling 4.0: видео суммарно {vid_secs:.1f} с — лимит {max_dur} с "
                f"(включая видео элементов).")

        shots, shot_secs = _kling4_multi_prompt(multi_prompt)
        if shots:
            secs = shot_secs
        elif duration > 0:
            secs = min(int(duration), max_dur)
            if secs < 3:
                secs = 3
        else:
            secs = int(src_dur) if src_dur else 5
        if secs > max_dur and not shots:
            print(f"[fal kling-4.0] длительность {secs} с зажата до {max_dur} с")
            secs = max_dur

        args = {"prompt": prompt, "resolution": resolution}
        if shots:
            args["multi_prompt"] = shots
        elif editing and duration <= 0:
            pass  # длительность возьмётся из исходника
        else:
            args["duration"] = secs
        if img_urls:
            args["image_urls"] = img_urls
        if start_url:
            args["start_image_url"] = start_url
        if end_url:
            args["end_image_url"] = end_url
        if els:
            args["elements"] = els
        if voices:
            args["voice_ids"] = voices
        if keep_audio:
            if not (vid_urls or src_url or n_el_video):
                raise RuntimeError("keep_audio: нужно хотя бы одно видео на входе.")
            args["keep_audio"] = True
        if hdr:
            args["hdr"] = True

        if editing:
            args["video_url"] = src_url
            if vid_urls:
                args["video_urls"] = vid_urls
            endpoint = "kling/v4/flash/video-to-video"
            has_video = True
            input_secs = src_dur or 0.0
        else:
            if not (img_urls or vid_urls or els or start_url):
                raise RuntimeError(
                    "Kling 4.0 Reference: нужен хотя бы один референс — "
                    "картинка, видео или элемент. Для генерации без референсов "
                    "используй ноду Kling 4.0 Video.")
            args["aspect_ratio"] = aspect_ratio
            if vid_urls:
                args["video_urls"] = vid_urls
            endpoint = f"kling/v4/{'flash/' if flash else ''}reference-to-video"
            has_video = bool(vid_urls or n_el_video)
            input_secs = vid_secs

        cost = _kling4_cost(resolution, secs, hdr=hdr, flash=flash,
                            has_video=has_video, input_secs=input_secs)
        tail = (f", вход {input_secs:.1f} с" if has_video and input_secs else "")
        print(f"[fal {endpoint}] референсы: {n_img_total} картинок / "
              f"{len(vid_urls) + bool(src_url)} видео / {len(els or [])} элементов")
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.2f} "
              f"({secs} с, {resolution}{' HDR' if hdr else ''}{tail})")
        result = _run_request(endpoint, args, est_seconds=secs * 30 + 90)
        video = (result or {}).get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "kling4_ref")


KLING_IMAGE4_ASPECTS = ["auto", "16:9", "9:16", "1:1", "4:3", "3:4",
                        "3:2", "2:3", "21:9"]
_KLING_IMAGE4_PRICE = {"2K": 0.063, "4K": 0.094, "8K": 0.157}


class KlingImage4:
    """Kling Image 4.0 через fal — фотореализм, чёткая типографика (до 2000
    символов текста в кадре), нативные 2K/4K/8K. Без картинок — text-to-image,
    с image_1..image_4 / image_urls — image-to-image (до 10 референсов,
    ссылки в промпте @Image1, @Element1).

    result_type = series — связная серия из одного промпта (слайды, комикс,
    раскадровка): series_amount 2–10 или auto. Оплата за каждую возвращённую
    картинку; референсы и элементы +$0.003 за штуку на запрос."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (["2K", "4K", "8K"], {"default": "2K"}),
                "aspect_ratio": (KLING_IMAGE4_ASPECTS, {"default": "auto"}),
                "result_type": (["single", "series"], {"default": "single", "tooltip":
                                                         "series — связная серия картинок из одного промпта"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 9, "tooltip":
                                         "только для result_type = single"}),
                "series_amount": ("STRING", {"default": "4", "tooltip":
                                               "2–10 или auto; только для series"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "image_urls": ("STRING", {"multiline": True, "default": ""}),
                "elements": ("STRING", {"multiline": True, "default": "", "tooltip":
                                          'JSON: [{"frontal_image_url": "...", "reference_image_urls": [...]}]; картинок и элементов вместе ≤10'}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Kling"

    def generate(self, prompt, resolution="2K", aspect_ratio="auto",
                 result_type="single", num_images=1, series_amount="4",
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 image_urls="", elements=""):
        _require_deps()
        if not (prompt or "").strip():
            raise RuntimeError("Kling Image 4.0: нужен prompt.")
        urls = (_upload_image_input(images_batch, 10)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 10:
                urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(image_urls, 10 - len(urls))
        els, _, _ = _kling4_elements(elements, flash=True)  # у картинок голосов нет
        if els and len(urls) + len(els) > 10:
            raise RuntimeError(
                f"Kling Image 4.0: картинок {len(urls)} + элементов {len(els)} "
                f"— вместе максимум 10.")

        args = {
            "prompt": prompt[:50000],
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "result_type": result_type,
        }
        if result_type == "series":
            sa = (series_amount or "4").strip().lower()
            if sa == "auto":
                args["series_amount"] = "auto"
                n_out = None
            else:
                try:
                    n = int(sa)
                except ValueError:
                    raise RuntimeError(
                        f"series_amount: «{series_amount}» — нужно число 2–10 или auto.")
                n = max(2, min(10, n))
                args["series_amount"] = n
                n_out = n
        else:
            n_out = int(num_images)
            args["num_images"] = n_out
        if urls:
            args["image_urls"] = urls
            endpoint = "kling/v4/image-to-image"
        else:
            endpoint = "kling/v4/text-to-image"
        if els:
            args["elements"] = els

        per = _KLING_IMAGE4_PRICE.get(resolution, 0.063)
        ref_fee = 0.003 * (len(urls) + len(els or []))
        if n_out is None:
            cost = f"~${per * 2 + ref_fee:.3f}–${per * 10 + ref_fee:.3f} (auto, 2–10 шт)"
        else:
            cost = f"~${per * n_out + ref_fee:.3f} ({n_out} шт)"
        print(f"[fal {endpoint}] ориентировочная стоимость: {cost}, {resolution}")
        result = _run_request(endpoint, args, est_seconds=30 * (n_out or 4))
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)


# ---------------------------------------------------------------------------
# Topaz Video Upscale
# ---------------------------------------------------------------------------

TOPAZ_MODELS = ["Proteus", "Artemis HQ", "Artemis MQ", "Artemis LQ",
                "Nyx", "Nyx Fast", "Nyx XL", "Nyx HF",
                "Gaia HQ", "Gaia CG", "Gaia 2",
                "Starlight Precise 1", "Starlight Precise 2",
                "Starlight Precise 2.5", "Starlight HQ", "Starlight Mini",
                "Starlight Sharp", "Starlight Fast 1", "Starlight Fast 2"]

# Тумблер тонких настроек: -1 = не отправлять (fal возьмёт дефолт модели)
_TOPAZ_TUNE = ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05,
                         "tooltip": "-1 = дефолт выбранной модели"})


def _topaz_cost_text(dur, w, h, factor, target_fps, model):
    if not dur or not w or not h:
        return "оценка недоступна (не удалось прочитать метаданные)"
    out_h = h * factor
    if out_h <= 720:
        per_sec = 0.01
    elif out_h <= 1080:
        per_sec = 0.02
    else:
        per_sec = 0.08
    if target_fps and target_fps >= 60:
        per_sec *= 2
    if model == "Gaia 2":
        per_sec /= 2
    return (f"~${dur * per_sec:.2f} "
            f"({dur:.1f} с, выход ~{int(w*factor)}x{int(out_h)})")


class TopazVideoUpscale:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "model": (TOPAZ_MODELS, {"default": "Proteus"}),
                "upscale_factor": ("FLOAT", {"default": 2.0, "min": 1.0,
                                             "max": 8.0, "step": 0.5}),
                "H264_output": ("BOOLEAN", {
                    "default": True,
                    "tooltip": "H264 совместимее (превью в браузере); "
                               "false = H265, меньше размер"}),
            },
            "optional": {
                "target_fps": ("INT", {
                    "default": 0, "min": 0, "max": 120,
                    "tooltip": "0 = не интерполировать кадры; "
                               ">0 = включить интерполяцию до этого fps"}),
                "compression": _TOPAZ_TUNE,
                "noise": _TOPAZ_TUNE,
                "halo": _TOPAZ_TUNE,
                "grain": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 0.1,
                                    "step": 0.01,
                                    "tooltip": "-1 = дефолт модели"}),
                "recover_detail": _TOPAZ_TUNE,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Topaz"

    def upscale(self, video, model, upscale_factor, H264_output,
                target_fps=0, compression=-1.0, noise=-1.0, halo=-1.0,
                grain=-1.0, recover_detail=-1.0):
        _require_deps()
        url, dur, w, h = _upload_video_input(video, label="видео для апскейла",
                                             min_duration=None)
        print(f"[fal fal-ai/topaz/upscale/video] ориентировочная стоимость: "
              f"{_topaz_cost_text(dur, w, h, upscale_factor, target_fps, model)}")
        args = {
            "video_url": url,
            "model": model,
            "upscale_factor": upscale_factor,
            "H264_output": H264_output,
        }
        if target_fps and target_fps > 0:
            args["target_fps"] = target_fps
        for name, val in (("compression", compression), ("noise", noise),
                          ("halo", halo), ("grain", grain),
                          ("recover_detail", recover_detail)):
            if val is not None and val >= 0:
                args[name] = val
        est = 60 + (dur or 10) * 15
        result = _run_request("fal-ai/topaz/upscale/video", args, est)
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(out["url"], "topaz_upscale")


# ---------------------------------------------------------------------------
# Модели с поддержкой пользовательских LoRA (FLUX / Wan / Qwen-Image Edit)
# ---------------------------------------------------------------------------

_LORA_URL_CACHE = {}  # (abspath, mtime, size) -> URL в fal storage


def _lora_choices():
    """Список LoRA из папки ComfyUI/models/loras для выпадающего списка."""
    try:
        import folder_paths
        return ["none"] + list(folder_paths.get_filename_list("loras"))
    except Exception:
        return ["none"]


_FAL_LORA_LIMIT = 1024 ** 3  # fal не принимает LoRA больше 1 ГБ


def _normalize_lora_url(url):
    """Ссылка на страницу файла -> ссылка на сам файл (Hugging Face blob/resolve)."""
    if "huggingface.co" in url and "/blob/" in url:
        url = url.replace("/blob/", "/resolve/", 1)
    return url


def _check_lora_url(url):
    """Проверяем доступность LoRA ДО отправки задания: fal качает файл со своей
    стороны без токенов, и закрытые репозитории Hugging Face отдают ему 403.
    Лучше упасть здесь с понятным текстом, чем через минуту очереди."""
    try:
        r = requests.head(url, allow_redirects=True, timeout=20)
        if r.status_code in (405, 501):  # HEAD не поддержан — пробуем поток
            r = requests.get(url, stream=True, timeout=20)
            r.close()
        code, ctype = r.status_code, (r.headers.get("Content-Type") or "").lower()
    except requests.RequestException:
        return  # сети нет или хост капризничает — не мешаем, решит fal
    if code in (401, 403):
        raise RuntimeError(
            f"LoRA по ссылке недоступна без авторизации (HTTP {code}):\n  {url}\n"
            f"Скорее всего это закрытый (gated) репозиторий Hugging Face — файл "
            f"отдаётся только после входа и принятия лицензии. У серверов fal "
            f"токена нет, поэтому скачать они не смогут.\n"
            f"Что делать: открой страницу модели, прими условия, скачай "
            f".safetensors вручную и положи в ComfyUI/models/loras — затем выбери "
            f"его в слоте lora_N (нода сама зальёт файл в fal storage). Если файл "
            f"тяжелее 1 ГБ, используй версию меньшего размера.")
    if code == 404:
        raise RuntimeError(f"LoRA по ссылке не найдена (HTTP 404):\n  {url}")
    if ctype.startswith("text/html"):
        raise RuntimeError(
            f"По ссылке отдаётся веб-страница, а не файл весов:\n  {url}\n"
            f"Нужна прямая ссылка на .safetensors (на Hugging Face это кнопка "
            f"download или адрес вида .../resolve/main/имя.safetensors).")


def _upload_lora(ref):
    """ref — URL или локальный путь к .safetensors. URL проверяется и уходит в
    fal как есть, локальный файл грузится в fal storage (кэш по mtime/размеру)."""
    if ref.lower().startswith(("http://", "https://")):
        ref = _normalize_lora_url(ref)
        _check_lora_url(ref)
        return ref
    if ref.lower().startswith("data:"):
        return ref
    if not os.path.isfile(ref):
        raise RuntimeError(f"Файл LoRA не найден и это не URL: {ref}")
    st = os.stat(ref)
    # проверяем лимит fal ДО долгой загрузки
    if st.st_size > _FAL_LORA_LIMIT:
        raise RuntimeError(
            f"LoRA {os.path.basename(ref)} весит {st.st_size / 1024**3:.2f} ГБ — "
            f"fal не принимает LoRA больше 1 ГБ. Похоже, это не обычная LoRA, "
            f"а полный файн-тюн или очень высокий ранг. Уменьши ранг при "
            f"обучении, сконвертируй в fp16/квантуй, либо используй LoRA "
            f"поменьше. (Проверка до загрузки — время и трафик не потрачены.)"
        )
    key = (os.path.abspath(ref), int(st.st_mtime), st.st_size)
    if key in _LORA_URL_CACHE:
        return _LORA_URL_CACHE[key]
    print(f"[fal] загружаю LoRA {os.path.basename(ref)} "
          f"({st.st_size / 1e6:.0f} МБ) в fal storage — первый раз может занять время")
    url = _fal_upload(ref, f"LoRA {os.path.basename(str(ref))}")
    _LORA_URL_CACHE[key] = url
    return url


def _lora_slot_inputs(n=3):
    """n слотов LoRA для секции optional INPUT_TYPES."""
    choices = _lora_choices()
    d = {}
    for i in range(1, n + 1):
        d[f"lora_{i}"] = (choices, {"default": "none"})
        d[f"lora_{i}_url"] = ("STRING", {
            "default": "",
            "tooltip": "URL весов (Civitai/HF) или путь к файлу; "
                       "перекрывает выбор из списка"})
        d[f"lora_{i}_scale"] = ("FLOAT", {
            "default": 1.0, "min": -2.0, "max": 2.0, "step": 0.05})
    return d


def _build_loras(kw, n=3, extra=None):
    """Собирает массив loras из kwargs слотов. extra — доп. поля в каждый
    элемент (например {'transformer': 'both'} для Wan 2.2)."""
    out = []
    for i in range(1, n + 1):
        name = kw.get(f"lora_{i}", "none")
        url = (kw.get(f"lora_{i}_url", "") or "").strip()
        scale = kw.get(f"lora_{i}_scale", 1.0)
        ref = None
        if url:
            ref = url
        elif name and name != "none":
            try:
                import folder_paths
                ref = folder_paths.get_full_path("loras", name) or name
            except Exception:
                ref = name
        if not ref:
            continue
        item = {"path": _upload_lora(ref), "scale": float(scale)}
        if extra:
            item.update(extra)
        out.append(item)
    return out


IMG_SIZES = ["landscape_16_9", "landscape_4_3", "square_hd", "square",
             "portrait_4_3", "portrait_16_9"]

# пиксели пресетов fal (для оценки стоимости по мегапикселям)
_PRESET_PX = {
    "square_hd": 1024 * 1024, "square": 512 * 512,
    "landscape_4_3": 1024 * 768, "portrait_4_3": 768 * 1024,
    "landscape_16_9": 1024 * 576, "portrait_16_9": 576 * 1024,
}
_FLUX2_RATE_MP = 0.021  # $ за мегапиксель выхода


def _img_size(preset, cw, ch):
    return {"width": cw, "height": ch} if cw > 0 and ch > 0 else preset


def _preset_px(preset, cw, ch):
    if cw > 0 and ch > 0:
        return cw * ch
    return _PRESET_PX.get(preset, 1024 * 1024)


def _loras_dir():
    try:
        import folder_paths
        dirs = folder_paths.get_folder_paths("loras")
        if dirs:
            os.makedirs(dirs[0], exist_ok=True)
            return dirs[0]
    except Exception:
        pass
    d = os.path.join(tempfile.gettempdir(), "loras_out")
    os.makedirs(d, exist_ok=True)
    return d


class Flux2LoraImage:
    """FLUX.2 [dev] с пользовательскими LoRA. Без картинок — text-to-image;
    с подключёнными image_1..image_3 — edit (до 3 референсов).
    ВНИМАНИЕ: LoRA для FLUX.2 не совместимы с FLUX.1 — нужны обученные под FLUX.2."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "image_1": ("IMAGE",),
            "image_2": ("IMAGE",),
            "image_3": ("IMAGE",),
            "num_inference_steps": ("INT", {"default": 28, "min": 1, "max": 60}),
            "guidance_scale": ("FLOAT", {"default": 2.5, "min": 0.0, "max": 20.0,
                                         "step": 0.1}),
            "acceleration": (["none", "regular", "high"], {"default": "regular"}),
            "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
            "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
            "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
        }
        opt.update(_lora_slot_inputs(3))
        opt["extra_image_urls"] = ("STRING", {"multiline": True, "default": ""})
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (IMG_SIZES, {"default": "landscape_16_9"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": opt,
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/LoRA"

    def generate(self, prompt, image_size, num_images, image_1=None, image_2=None,
                 image_3=None, num_inference_steps=28, guidance_scale=2.5,
                 acceleration="regular", custom_width=0, custom_height=0,
                 seed=-1, extra_image_urls="", **kw):
        _require_deps()
        loras = _build_loras(kw, 3)
        urls = []
        for img in (image_1, image_2, image_3):
            if img is not None and len(urls) < 3:
                urls += _upload_image_input(img, 3 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 3 - len(urls))
        args = {
            "prompt": prompt,
            "image_size": _img_size(image_size, custom_width, custom_height),
            "num_images": num_images,
            "num_inference_steps": num_inference_steps,
            "guidance_scale": guidance_scale,
            "acceleration": acceleration,
            "output_format": "png",
        }
        if loras:
            args["loras"] = loras
        _seed_arg(args, seed)
        if urls:
            args["image_urls"] = urls
            endpoint = "fal-ai/flux-2/lora/edit"
        else:
            endpoint = "fal-ai/flux-2/lora"
        mp = _preset_px(image_size, custom_width, custom_height) / 1e6
        cost = _FLUX2_RATE_MP * mp * num_images
        print(f"[fal {endpoint}] картинок: {len(urls)}, LoRA: {len(loras)} шт, "
              f"ориентировочная стоимость: ~${cost:.3f} ({mp:.2f} МП x{num_images})")
        result = _run_request(endpoint, args, est_seconds=15 * num_images)
        out = [i["url"] for i in (result or {}).get("images", []) if i.get("url")]
        if not out:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(out), "\n".join(out)


class FluxLoraTrainer:
    """Обучение FLUX LoRA на fal из IMAGE-батча. fast — универсальный,
    portrait — под лица/людей. Кадры сохраняются в PNG, при наличии — капшны
    (по строке на кадр), зипуются и грузятся в fal. Готовая LoRA скачивается
    в models/loras и сразу пригодна для ноды FLUX.2 LoRA.
    ВНИМАНИЕ: обучение платное и идёт несколько минут."""

    _TRAINERS = {
        "fast": "fal-ai/flux-lora-fast-training",
        "portrait": "fal-ai/flux-lora-portrait-trainer",
    }

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "trigger": ("STRING", {"default": "",
                                       "tooltip": "слово-активатор (имя персонажа/стиля)"}),
                "trainer": (list(cls._TRAINERS), {"default": "fast"}),
                "steps": ("INT", {"default": 1000, "min": 100, "max": 6000,
                                  "tooltip": "fast ~1000, portrait ~2500"}),
            },
            "optional": {
                "captions": ("STRING", {"multiline": True, "default": "",
                                        "tooltip": "по строке на кадр; пусто = "
                                                   "авто-капшн (или только trigger)"}),
                "is_style": ("BOOLEAN", {"default": False,
                                         "tooltip": "fast: обучение стиля, "
                                                    "без масок/авто-капшнов"}),
                "create_masks": ("BOOLEAN", {"default": True,
                                             "tooltip": "сегментация субъекта"}),
                "learning_rate": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 0.01,
                                            "step": 0.00001,
                                            "tooltip": "0 = дефолт тренера"}),
                "output_name": ("STRING", {"default": "",
                                           "tooltip": "имя .safetensors; пусто = авто"}),
                "auto_download": ("BOOLEAN", {"default": True,
                                              "tooltip": "скачать LoRA в models/loras"}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING", "STRING")
    RETURN_NAMES = ("lora_path", "lora_url", "config_url")
    FUNCTION = "train"
    CATEGORY = "fal/Train"
    OUTPUT_NODE = True

    def train(self, images, trigger, trainer, steps, captions="",
              is_style=False, create_masks=True, learning_rate=0.0,
              output_name="", auto_download=True):
        _require_deps()
        import zipfile
        pils = _tensor_batch_to_pil(images)
        n = len(pils)
        min_n = 10 if trainer == "portrait" else 4
        if n < min_n:
            print(f"[fal train] предупреждение: {n} кадров — тренер '{trainer}' "
                  f"рекомендует минимум {min_n}. Качество может пострадать.")
        cap_lines = [c.strip() for c in (captions or "").splitlines()]

        tmpdir = tempfile.mkdtemp(prefix="flux_train_")
        zip_path = os.path.join(tempfile.gettempdir(),
                                f"flux_train_{os.getpid()}.zip")
        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
                for i, img in enumerate(pils):
                    name = f"img_{i:03d}"
                    p = os.path.join(tmpdir, name + ".png")
                    img.save(p, "PNG")
                    z.write(p, name + ".png")
                    if i < len(cap_lines) and cap_lines[i]:
                        cp = os.path.join(tmpdir, name + ".txt")
                        with open(cp, "w", encoding="utf-8") as f:
                            f.write(cap_lines[i])
                        z.write(cp, name + ".txt")
            print(f"[fal train] загружаю датасет: {n} кадров, "
                  f"капшнов: {sum(1 for c in cap_lines[:n] if c)}")
            data_url = fal_client.upload_file(zip_path)
        finally:
            for f in os.listdir(tmpdir):
                try:
                    os.unlink(os.path.join(tmpdir, f))
                except OSError:
                    pass
            try:
                os.rmdir(tmpdir)
            except OSError:
                pass
            try:
                os.unlink(zip_path)
            except OSError:
                pass

        endpoint = self._TRAINERS[trainer]
        args = {"images_data_url": data_url, "steps": steps}
        if trainer == "portrait":
            if trigger.strip():
                args["trigger_phrase"] = trigger.strip()
            if learning_rate > 0:
                args["learning_rate"] = learning_rate
            if create_masks:
                args["create_masks"] = True
        else:  # fast
            if trigger.strip():
                args["trigger_word"] = trigger.strip()
            args["is_style"] = is_style
            if not is_style:
                args["create_masks"] = create_masks
            if learning_rate > 0:
                args["learning_rate"] = learning_rate

        print(f"[fal {endpoint}] старт обучения: {steps} шагов "
              f"(это займёт несколько минут, задача платная)")
        result = _run_request(endpoint, args, est_seconds=steps * 0.6 + 180)
        lora = (result or {}).get("diffusers_lora_file") or {}
        lora_url = lora.get("url")
        cfg_url = ((result or {}).get("config_file") or {}).get("url", "")
        if not lora_url:
            raise RuntimeError(f"fal не вернул LoRA: {result}")

        local_path = ""
        if auto_download:
            base = output_name.strip() or (trigger.strip() or "flux") + f"_{trainer}"
            if not base.endswith(".safetensors"):
                base += ".safetensors"
            loras_dir = _loras_dir()
            local_path = os.path.join(loras_dir, base)
            data = _download_bytes(lora_url)
            with open(local_path, "wb") as f:
                f.write(data)
            print(f"[fal train] LoRA сохранена: {local_path} "
                  f"({len(data)/1e6:.0f} МБ)")
        return (local_path, lora_url, cfg_url)


# $ за шаг обучения H3 LoRA; fal списывает max(100, number_of_steps) шагов
_H3_TRAIN_RATE = {"t2v": 0.005, "i2v": 0.01, "flf2v": 0.01, "ref2va": 0.015}
_H3_TRAIN_VIDEO_EXT = (".mp4", ".mov", ".avi", ".mkv")
# доп. файлы клипа <stem>.<kind>.<ext>, которые принимает каждый режим
_H3_TRAIN_SIDECARS = {
    "t2v": (),
    "i2v": ("first_frame",),
    "flf2v": ("first_frame", "last_frame"),
    "ref2va": ("ref_1", "ref_2", "ref_3", "ref_4"),
}
_H3_SIDECAR_RE = re.compile(r"^(.+)\.(first_frame|last_frame|ref_[1-4])\.([^.]+)$",
                            re.IGNORECASE)


def _h3_train_frames(n):
    """Ближайшее допустимое число кадров: frames % 17 == 5, 22..124."""
    k = min(7, max(1, round((int(n) - 5) / 17)))
    return 17 * k + 5


def _h3_train_files(folder, mode):
    """Файлы датасета из папки: клипы, .txt-капшны с тем же именем и
    доп. файлы режима (i2v/flf2v — кадры, ref2va — референсы)."""
    allowed = _H3_TRAIN_SIDECARS[mode]
    names = sorted(f for f in os.listdir(folder)
                   if os.path.isfile(os.path.join(folder, f)))
    clips, sidecars, skipped = [], [], []
    for f in names:
        m = _H3_SIDECAR_RE.match(f)
        if m:
            sidecars.append((m.group(1), m.group(2).lower(), f))
        elif f.lower().endswith(_H3_TRAIN_VIDEO_EXT):
            clips.append(f)
    stems = {os.path.splitext(c)[0] for c in clips}
    files = list(clips)
    captions = 0
    for f in names:
        stem, ext = os.path.splitext(f)
        if ext.lower() == ".txt" and stem in stems:
            files.append(f)
            captions += 1
    for stem, kind, f in sidecars:
        if stem in stems and kind in allowed:
            files.append(f)
        else:
            skipped.append(f)
    used = set(files)
    skipped += [f for f in names if f not in used and f not in skipped]
    return clips, captions, files, skipped


class MinimaxH3LoraTrainer:
    """Обучение LoRA для MiniMax H3 на fal. Датасет — папка с видеоклипами
    (.mp4/.mov/.avi/.mkv) и капшнами .txt с тем же именем; нода упакует её
    в zip и загрузит. Можно указать и готовый .zip или URL архива.
    Режим определяет, под какую ноду генерации учится LoRA:
      t2v — текст в видео; i2v — с первого кадра (<клип>.first_frame.png);
      flf2v — по первому/последнему кадру (<клип>.first_frame.png,
      <клип>.last_frame.png); ref2va — по референсам (<клип>.ref_1..ref_4.<ext>:
      картинки, видео или звук).
    Готовая LoRA скачивается в models/loras: t2v/i2v/flf2v подключаются в
    MiniMax H3 Video LoRA (без картинки / с image / image + end_image),
    ref2va — в MiniMax H3 Reference-to-Video.
    ВНИМАНИЕ: обучение платное и идёт долго."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "dataset": ("STRING", {
                    "default": "",
                    "tooltip": "папка с клипами и .txt-капшнами, путь к .zip "
                               "или URL архива. Лучше от 10 клипов. Только "
                               "видео: картинки как обучающие файлы fal отклонит"}),
                "mode": (list(_H3_TRAIN_RATE), {
                    "default": "t2v",
                    "tooltip": "t2v $0.005/шаг, i2v и flf2v $0.01/шаг, "
                               "ref2va $0.015/шаг (минимум 100 шагов)"}),
                "trigger_phrase": ("STRING", {
                    "default": "",
                    "tooltip": "добавляется в начало каждого капшна"}),
                "number_of_steps": ("INT", {"default": 2000, "min": 100,
                                            "max": 15000, "step": 100}),
                "rank": (["8", "16", "32", "64", "128"], {"default": "32"}),
                "learning_rate": ("FLOAT", {"default": 0.0002, "min": 0.000001,
                                            "max": 1.0, "step": 0.00001,
                                            "round": False}),
                "number_of_frames": ("INT", {
                    "default": 73, "min": 22, "max": 124, "step": 17,
                    "tooltip": "кадров в обучающем сэмпле: 22, 39, 56, 73, 90, "
                               "107, 124 (frames % 17 == 5). Другое значение "
                               "нода округлит до ближайшего допустимого"}),
                "frame_rate": ("INT", {"default": 24, "min": 8, "max": 60}),
                "resolution": (["low", "medium", "high"], {"default": "medium"}),
                "aspect_ratio": (["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
                                 {"default": "16:9"}),
            },
            "optional": {
                "first_frame_p": ("FLOAT", {
                    "default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05,
                    "tooltip": "i2v/flf2v: вероятность обусловливания первым "
                               "кадром. -1 = дефолт fal (i2v 0.5, flf2v 0.2)"}),
                "last_frame_p": ("FLOAT", {
                    "default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05,
                    "tooltip": "flf2v: последним кадром. -1 = дефолт fal (0.2)"}),
                "first_last_frame_p": ("FLOAT", {
                    "default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05,
                    "tooltip": "flf2v: первым и последним сразу. -1 = дефолт "
                               "fal (0.4)"}),
                "reference_p": ("FLOAT", {
                    "default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05,
                    "tooltip": "ref2va: референсами. -1 = дефолт fal (0.9)"}),
                "resume_from_lora_url": ("STRING", {
                    "default": "",
                    "tooltip": "ref2va: продолжить с LoRA этого тренера "
                               "(URL); ещё number_of_steps шагов"}),
                "auto_scale_input": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "подогнать клипы под число кадров и fps"}),
                "split_input_into_scenes": ("BOOLEAN", {
                    "default": True,
                    "tooltip": "резать длинные клипы на сцены. Доп. файлы "
                               "(кадры/референсы) у разрезанных клипов теряются"}),
                "split_threshold": ("FLOAT", {
                    "default": 30.0, "min": 1.0, "max": 60.0, "step": 1.0,
                    "tooltip": "резать клипы длиннее стольких секунд"}),
                "strict_dataset": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "падать на пустых капшнах, нехватке доп. файлов "
                               "и клипах без звука вместо подстановки дефолтов"}),
                "debug_dataset": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "вернуть архив датасета после препроцессинга fal"}),
                "output_name": ("STRING", {"default": "",
                                           "tooltip": "имя .safetensors; пусто = авто"}),
                "auto_download": ("BOOLEAN", {"default": True,
                                              "tooltip": "скачать LoRA в models/loras"}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("lora_path", "lora_url", "config_url", "debug_dataset_url")
    FUNCTION = "train"
    CATEGORY = "fal/Train"
    OUTPUT_NODE = True

    def _upload_dataset(self, dataset, mode):
        import zipfile
        src = (dataset or "").strip().strip('"')
        if not src:
            raise ValueError("dataset: укажи папку с клипами, .zip или URL")
        if src.startswith(("http://", "https://")):
            return src
        if os.path.isfile(src):
            if not src.lower().endswith(".zip"):
                raise ValueError(f"dataset: ожидалась папка или .zip — {src}")
            print(f"[fal H3 train] загружаю архив {src}")
            return fal_client.upload_file(src)
        if not os.path.isdir(src):
            raise ValueError(f"dataset: папка не найдена — {src}")

        clips, captions, files, skipped = _h3_train_files(src, mode)
        if not clips:
            raise ValueError(f"dataset: в {src} нет клипов "
                             f"({', '.join(_H3_TRAIN_VIDEO_EXT)})")
        if len(clips) < 10:
            print(f"[fal H3 train] предупреждение: {len(clips)} клипов — "
                  f"fal рекомендует минимум 10")
        if skipped:
            print(f"[fal H3 train] не вошли в датасет ({mode}): "
                  f"{', '.join(skipped[:10])}"
                  + (f" и ещё {len(skipped) - 10}" if len(skipped) > 10 else ""))
        extra = len(files) - len(clips) - captions
        fd, zip_path = tempfile.mkstemp(prefix="h3_train_", suffix=".zip")
        os.close(fd)
        try:
            # видео уже сжато — кладём без компрессии
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
                for f in files:
                    z.write(os.path.join(src, f), f)
            print(f"[fal H3 train] загружаю датасет: {len(clips)} клипов, "
                  f"капшнов: {captions}, доп. файлов: {extra} "
                  f"({os.path.getsize(zip_path)/1e6:.0f} МБ)")
            return fal_client.upload_file(zip_path)
        finally:
            try:
                os.unlink(zip_path)
            except OSError:
                pass

    def train(self, dataset, mode, trigger_phrase, number_of_steps, rank,
              learning_rate, number_of_frames, frame_rate, resolution,
              aspect_ratio, first_frame_p=-1.0, last_frame_p=-1.0,
              first_last_frame_p=-1.0, reference_p=-1.0,
              resume_from_lora_url="", auto_scale_input=False,
              split_input_into_scenes=True, split_threshold=30.0,
              strict_dataset=False, debug_dataset=False, output_name="",
              auto_download=True):
        _require_deps()
        frames = _h3_train_frames(number_of_frames)
        if frames != number_of_frames:
            print(f"[fal H3 train] number_of_frames {number_of_frames} -> "
                  f"{frames} (нужно frames % 17 == 5)")

        endpoint = f"minimax/h3/{mode}/trainer"
        args = {
            "training_data_url": self._upload_dataset(dataset, mode),
            "number_of_steps": int(number_of_steps),
            "rank": int(rank),
            "learning_rate": float(learning_rate),
            "number_of_frames": frames,
            "frame_rate": int(frame_rate),
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "auto_scale_input": bool(auto_scale_input),
            "split_input_into_scenes": bool(split_input_into_scenes),
            "split_input_duration_threshold": float(split_threshold),
            "strict_dataset": bool(strict_dataset),
            "debug_dataset": bool(debug_dataset),
        }
        if trigger_phrase.strip():
            args["trigger_phrase"] = trigger_phrase.strip()
        probs = {
            "i2v": {"first_frame_conditioning_p": first_frame_p},
            "flf2v": {"first_frame_conditioning_p": first_frame_p,
                      "last_frame_conditioning_p": last_frame_p,
                      "first_last_frame_conditioning_p": first_last_frame_p},
            "ref2va": {"reference_conditioning_p": reference_p},
        }.get(mode, {})
        for k, v in probs.items():
            if v >= 0:
                args[k] = float(v)
        if mode == "ref2va" and resume_from_lora_url.strip():
            args["resume_from_lora_url"] = resume_from_lora_url.strip()

        cost = _H3_TRAIN_RATE[mode] * max(100, int(number_of_steps))
        print(f"[fal {endpoint}] старт обучения: {number_of_steps} шагов, "
              f"rank {rank}, {frames} кадров. Ориентировочная стоимость "
              f"~${cost:.2f} (задача платная и долгая)")
        result = _run_request(endpoint, args,
                              est_seconds=number_of_steps * 1.5 + 600) or {}
        lora_url = (result.get("lora_file") or {}).get("url")
        cfg_url = (result.get("config_file") or {}).get("url", "")
        dbg_url = (result.get("debug_dataset") or {}).get("url", "")
        if not lora_url:
            raise RuntimeError(f"fal не вернул LoRA: {result}")
        if dbg_url:
            print(f"[fal H3 train] датасет после препроцессинга: {dbg_url}")

        local_path = ""
        if auto_download:
            base = output_name.strip() or \
                f"h3_{mode}_{trigger_phrase.strip() or 'lora'}"
            base = re.sub(r'[\\/:*?"<>|\s]+', "_", base)
            if base.endswith(".safetensors"):
                base = base[:-len(".safetensors")]
            loras_dir = _loras_dir()
            local_path = os.path.join(loras_dir, base + ".safetensors")
            i = 2
            while os.path.exists(local_path):  # платную LoRA не перезаписываем
                local_path = os.path.join(loras_dir, f"{base}_{i}.safetensors")
                i += 1
            data = _download_bytes(lora_url)
            with open(local_path, "wb") as f:
                f.write(data)
            print(f"[fal H3 train] LoRA сохранена: {local_path} "
                  f"({len(data)/1e6:.0f} МБ)")
        return (local_path, lora_url, cfg_url, dbg_url)


class QwenImageEditLora:
    """Qwen-Image Edit Plus (2509) с пользовательскими LoRA (до 3). Принимает
    несколько картинок (image + image_2 + image_3 + URL) — редактирование и
    композиция по нескольким референсам. В отличие от закрытой Qwen Image Max,
    здесь свои LoRA."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "image_2": ("IMAGE",),
            "image_3": ("IMAGE",),
            "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
            "num_inference_steps": ("INT", {"default": 30, "min": 1, "max": 60}),
            "guidance_scale": ("FLOAT", {"default": 4.0, "min": 0.0, "max": 20.0,
                                         "step": 0.1}),
            "acceleration": (["none", "regular"], {"default": "none"}),
            "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
            "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 32}),
            "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
        }
        opt.update(_lora_slot_inputs(3))
        opt["extra_image_urls"] = ("STRING", {"multiline": True, "default": ""})
        return {
            "required": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (IMG_SIZES, {"default": "square_hd"}),
            },
            "optional": opt,
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/LoRA"

    def generate(self, image, prompt, image_size, image_2=None, image_3=None,
                 negative_prompt="", num_inference_steps=30, guidance_scale=4.0,
                 acceleration="none", num_images=1, custom_width=0,
                 custom_height=0, seed=-1, extra_image_urls="", **kw):
        _require_deps()
        loras = _build_loras(kw, 3)
        urls = []
        for img in (image, image_2, image_3):
            if img is not None and len(urls) < 10:
                urls += _upload_image_input(img, 10 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 10 - len(urls))
        args = {
            "prompt": prompt,
            "image_urls": urls,
            "image_size": _img_size(image_size, custom_width, custom_height),
            "num_inference_steps": num_inference_steps,
            "guidance_scale": guidance_scale,
            "acceleration": acceleration,
            "num_images": num_images,
            "output_format": "png",
        }
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        if loras:
            args["loras"] = loras
        _seed_arg(args, seed)
        print(f"[fal fal-ai/qwen-image-edit-plus-lora] картинок: {len(urls)}, "
              f"LoRA: {len(loras)} шт")
        result = _run_request("fal-ai/qwen-image-edit-plus-lora", args,
                              est_seconds=20 * num_images)
        out = [i["url"] for i in (result or {}).get("images", []) if i.get("url")]
        if not out:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(out), "\n".join(out)


# ---------------------------------------------------------------------------
# Wan 3.0 (Alibaba) — t2v, i2v и reference; звук в комплекте, без LoRA
# ---------------------------------------------------------------------------

WAN30_RES = ["1080p", "720p", "480p"]
WAN30_ASPECTS = ["adaptive", "16:9", "4:3", "1:1", "3:4", "9:16"]
# $ за секунду выхода — одинаково для t2v, i2v и reference
_WAN30_RATE = {"480p": 0.05, "720p": 0.10, "1080p": 0.20}


def _wan30_cost(resolution, secs, input_secs=0.0):
    """С видео-референсами оплачивается и длительность входа."""
    return _WAN30_RATE.get(resolution, 0.10) * (secs + input_secs)


class Wan30Video:
    """Wan 3.0 (Alibaba Tongyi) через fal — 2–30 секунд одним дублем, до 1080p,
    со звуком. Режим выбирается по входам:

    без медиа — text-to-video (prompt); с image — image-to-video плюс end_image
    как последний кадр; с reference_1..4 / reference_urls / видео- и
    аудио-референсами — reference-to-video (до 10 картинок, 5 видео и 5 аудио;
    видео и аудио суммарно до 15 с каждый тип).

    enable_thinking включает рассуждение перед генерацией и обязателен для
    web_url (публичная страница) и file_url (документ). duration = 0 — умная
    длительность: модель выбирает её сама по промпту и референсам.

    Цена одинаковая во всех режимах: $0.05/0.10/0.20 за секунду
    (480p/720p/1080p); с видео-референсами оплачивается и длительность входа.
    LoRA у Wan 3.0 нет.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (WAN30_RES, {"default": "1080p"}),
                "duration": ("INT", {"default": 5, "min": 0, "max": 30,
                                     "tooltip": "0 = умная длительность: модель "
                                                "выберет сама по промпту"}),
                "aspect_ratio": (WAN30_ASPECTS, {"default": "adaptive"}),
                "audio": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр; нужен image"}),
                "reference_1": ("IMAGE",),
                "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",),
                "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": "",
                                              "tooltip": "картинки-референсы: URL или путь"}),
                "reference_video_1": ("VIDEO", {"tooltip":
                                                "до 5 роликов, суммарно до 15 с; вход оплачивается"}),
                "reference_video_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_audio_1": ("AUDIO",),
                "reference_audio_urls": ("STRING", {"multiline": True, "default": "",
                                                    "tooltip": "аудио-референсы, суммарно до 15 с"}),
                "web_url": ("STRING", {"default": "", "tooltip":
                                       "публичная страница; требует enable_thinking"}),
                "file_url": ("STRING", {"default": "", "tooltip":
                                        "документ по URL; требует enable_thinking"}),
                "enable_thinking": ("BOOLEAN", {"default": False}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": False}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("STRING",)
    RETURN_NAMES = RETURN_NAMES + ("actual_prompt",)
    FUNCTION = "generate"
    CATEGORY = "fal/Wan"

    def generate(self, prompt, resolution="1080p", duration=5,
                 aspect_ratio="adaptive", audio=True, image=None, end_image=None,
                 reference_1=None, reference_2=None, reference_3=None,
                 reference_4=None, reference_urls="", reference_video_1=None,
                 reference_video_urls="", reference_audio_1=None,
                 reference_audio_urls="", web_url="", file_url="",
                 enable_thinking=False, enable_prompt_expansion=False, seed=-1):
        _require_deps()
        img_refs = []
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(img_refs) < 10:
                img_refs += _upload_image_input(r, 10 - len(img_refs))
        img_refs += _resolve_media_list(reference_urls, 10 - len(img_refs))

        vid_refs, vid_secs = [], 0.0
        if reference_video_1 is not None:
            url, dur, _, _, _ = _upload_video_input_ex(
                reference_video_1, label="видео-референс", min_duration=0.0)
            vid_refs.append(url)
            vid_secs += dur or 0.0
        vid_refs += _resolve_media_list(reference_video_urls, 5 - len(vid_refs))
        if vid_secs > 15.05:
            raise RuntimeError(
                f"Wan 3.0: видео-референсы суммарно {vid_secs:.1f} с - лимит 15 с.")

        aud_refs = []
        if reference_audio_1 is not None:
            aud_refs.append(_upload_audio_input(reference_audio_1))
        aud_refs += _resolve_media_list(reference_audio_urls, 5 - len(aud_refs))

        if (web_url.strip() or file_url.strip()) and not enable_thinking:
            raise RuntimeError(
                "Wan 3.0: web_url и file_url работают только с enable_thinking = true.")
        if end_image is not None and image is None:
            raise RuntimeError("Wan 3.0: end_image работает только вместе с image.")

        args = {
            "prompt": prompt,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "audio": bool(audio),
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_thinking": bool(enable_thinking),
        }
        if duration > 0:
            args["duration"] = int(duration)
        if image is not None:
            args["start_image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]

        reference_mode = bool(img_refs or vid_refs or aud_refs
                              or web_url.strip() or file_url.strip())
        if reference_mode:
            endpoint = "alibaba/wan-3.0/reference-to-video"
            if img_refs:
                args["reference_image_urls"] = img_refs
            if vid_refs:
                args["reference_video_urls"] = vid_refs
            if aud_refs:
                args["reference_audio_urls"] = aud_refs
            if web_url.strip():
                args["web_url"] = web_url.strip()
            if file_url.strip():
                args["file_url"] = file_url.strip()
            if image is not None:
                print("[fal wan-3.0] image и референсы вместе: в reference-режиме "
                      "первый кадр не отправляется - референсы важнее")
                args.pop("start_image_url", None)
                args.pop("end_image_url", None)
        elif image is not None:
            endpoint = "alibaba/wan-3.0/image-to-video"
        else:
            endpoint = "alibaba/wan-3.0/text-to-video"
            if not prompt.strip():
                raise RuntimeError("Wan 3.0: для text-to-video нужен prompt.")

        _seed_arg(args, seed)
        secs = int(duration) if duration > 0 else 8  # для оценки при умной длительности
        cost = _wan30_cost(resolution, secs, vid_secs)
        tail = (f", вход {vid_secs:.1f} с" if vid_secs else "") +                (" (умная длительность)" if duration <= 0 else "")
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.2f} "
              f"({secs} с, {resolution}{tail})")
        result = _run_request(endpoint, args, est_seconds=secs * 6 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        if result.get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}, "
                  f"длительность: {result.get('duration')}")
        return _finish(video["url"], "wan30") + (result.get("actual_prompt") or "",)


# ---------------------------------------------------------------------------
# Сегментация: SAM 2 (image/video) и EVF-SAM (по тексту)
# ---------------------------------------------------------------------------

def _parse_points(text):
    """Строки 'x,y[,label[,frame]]' -> список PointPrompt (label 1=объект,0=фон)."""
    pts = []
    for line in (text or "").splitlines():
        line = line.strip().replace(";", ",")
        if not line:
            continue
        p = [s for s in (x.strip() for x in line.split(",")) if s != ""]
        if len(p) < 2:
            continue
        pts.append({
            "x": int(float(p[0])), "y": int(float(p[1])),
            "label": int(float(p[2])) if len(p) >= 3 else 1,
            "frame_index": int(float(p[3])) if len(p) >= 4 else 0,
        })
    return pts


def _parse_boxes(text):
    """Строки 'x_min,y_min,x_max,y_max[,frame]' -> список BoxPrompt."""
    boxes = []
    for line in (text or "").splitlines():
        line = line.strip().replace(";", ",")
        if not line:
            continue
        p = [s for s in (x.strip() for x in line.split(",")) if s != ""]
        if len(p) < 4:
            continue
        boxes.append({
            "x_min": int(float(p[0])), "y_min": int(float(p[1])),
            "x_max": int(float(p[2])), "y_max": int(float(p[3])),
            "frame_index": int(float(p[4])) if len(p) >= 5 else 0,
        })
    return boxes


def _single_url(result):
    for key in ("image", "mask", "file"):
        v = (result or {}).get(key)
        if isinstance(v, dict) and v.get("url"):
            return v["url"]
    imgs = (result or {}).get("images")
    if imgs and isinstance(imgs, list) and imgs[0].get("url"):
        return imgs[0]["url"]
    return None


def _download_mask_and_image(url):
    """Скачанный PNG -> (IMAGE (1,H,W,3), MASK (1,H,W))."""
    import torch
    data = _download_bytes(url)
    img = Image.open(io.BytesIO(data)).convert("RGB")
    rgb = np.asarray(img).astype(np.float32) / 255.0
    mask = np.asarray(img.convert("L")).astype(np.float32) / 255.0
    return torch.from_numpy(rgb)[None, ...], torch.from_numpy(mask)[None, ...]


class SAM2Image:
    """SAM 2 — сегментация картинки по точкам/боксам. Точки: строки 'x,y,label'
    (label 1=объект, 0=фон); боксы: 'x_min,y_min,x_max,y_max'. Координаты — в
    пикселях входной картинки. Выход: визуализация (IMAGE) и маска (MASK)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {"image": ("IMAGE",)},
            "optional": {
                "points": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "по строке: x,y  или  x,y,label"}),
                "boxes": ("STRING", {"multiline": True, "default": "",
                                     "tooltip": "по строке: x_min,y_min,x_max,y_max"}),
                "apply_mask": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "True — наложить маску на картинку; "
                               "False — вернуть саму маску (для выхода MASK)"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("image", "mask")
    FUNCTION = "segment"
    CATEGORY = "fal/Segment"

    def segment(self, image, points="", boxes="", apply_mask=False):
        _require_deps()
        pts, bxs = _parse_points(points), _parse_boxes(boxes)
        if not pts and not bxs:
            raise RuntimeError(
                "SAM 2 нужна хотя бы одна подсказка: добавь точку 'x,y' в points "
                "или бокс в boxes (координаты в пикселях картинки).")
        args = {"image_url": _upload_image_input(image, 1)[0],
                "apply_mask": apply_mask, "output_format": "png"}
        if pts:
            args["prompts"] = pts
        if bxs:
            args["box_prompts"] = bxs
        print(f"[fal fal-ai/sam2/image] точек: {len(pts)}, боксов: {len(bxs)}")
        result = _run_request("fal-ai/sam2/image", args, est_seconds=20)
        url = _single_url(result)
        if not url:
            raise RuntimeError(f"fal не вернул результат: {result}")
        return _download_mask_and_image(url)


class SAM2Video:
    """SAM 2 — сегментация и трекинг объекта в видео. Укажи точку/бокс на кадре
    (frame_index, по умолчанию 0), модель протянет маску через всё видео."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {"video": ("VIDEO",)},
            "optional": {
                "points": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "x,y,label,frame — по строке"}),
                "boxes": ("STRING", {"multiline": True, "default": "",
                                     "tooltip": "x_min,y_min,x_max,y_max,frame"}),
                "apply_mask": ("BOOLEAN", {"default": True,
                                           "tooltip": "наложить маску на видео"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "segment"
    CATEGORY = "fal/Segment"

    def segment(self, video, points="", boxes="", apply_mask=True):
        _require_deps()
        pts, bxs = _parse_points(points), _parse_boxes(boxes)
        if not pts and not bxs:
            raise RuntimeError(
                "SAM 2 video нужна подсказка: точка 'x,y' или бокс на кадре "
                "(frame_index, по умолчанию 0).")
        url, _, _, _ = _upload_video_input(video, label="видео для сегментации",
                                           min_duration=None)
        args = {"video_url": url, "apply_mask": apply_mask}
        if pts:
            args["prompts"] = pts
        if bxs:
            args["box_prompts"] = bxs
        print(f"[fal fal-ai/sam2/video] точек: {len(pts)}, боксов: {len(bxs)}")
        result = _run_request("fal-ai/sam2/video", args, est_seconds=180)
        video_out = (result or {}).get("video") or {}
        if not video_out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video_out["url"], "sam2")


class EVFSAM:
    """EVF-SAM — сегментация по текстовому описанию. Напиши, что выделить
    ('hair', 'lips', 'the person', 'красная машина'). Возвращает бинарную маску.
    semantic_type=True — для частей тела/лица."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
            },
            "optional": {
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "semantic_type": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "семантический режим — для частей тела/лица"}),
                "revert_mask": ("BOOLEAN", {"default": False,
                                            "tooltip": "инвертировать маску"}),
                "fill_holes": ("BOOLEAN", {"default": False}),
                "expand_mask": ("INT", {"default": 0, "min": 0, "max": 128,
                                        "tooltip": "расширить маску на N пикселей"}),
                "blur_mask": ("INT", {"default": 0, "min": 0, "max": 99, "step": 2,
                                      "tooltip": "размытие краёв (нечётное ядро)"}),
            },
        }

    RETURN_TYPES = ("MASK", "IMAGE")
    RETURN_NAMES = ("mask", "image")
    FUNCTION = "segment"
    CATEGORY = "fal/Segment"

    def segment(self, image, prompt, negative_prompt="", semantic_type=False,
                revert_mask=False, fill_holes=False, expand_mask=0, blur_mask=0):
        _require_deps()
        args = {
            "image_url": _upload_image_input(image, 1)[0],
            "prompt": prompt,
            "mask_only": True,
            "semantic_type": semantic_type,
            "revert_mask": revert_mask,
            "fill_holes": fill_holes,
        }
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        if expand_mask > 0:
            args["expand_mask"] = expand_mask
        if blur_mask > 0:
            args["blur_mask"] = blur_mask if blur_mask % 2 == 1 else blur_mask + 1
        print(f"[fal fal-ai/evf-sam] сегментация по тексту: «{prompt[:40]}»")
        result = _run_request("fal-ai/evf-sam", args, est_seconds=20)
        url = _single_url(result)
        if not url:
            raise RuntimeError(f"fal не вернул результат: {result}")
        img, mask = _download_mask_and_image(url)
        return mask, img


# ---------------------------------------------------------------------------
# LTX-2.3 (Lightricks): text/image/reference-to-video + LoRA, extend, reframe
# ---------------------------------------------------------------------------

_LTX_SIZES = ["auto", "landscape_16_9", "landscape_4_3", "square_hd", "square",
              "portrait_4_3", "portrait_16_9"]

# Стандартные пресеты ImageSize у fal (для видео обычно задают custom_width/height)
_LTX_WH = {
    "landscape_16_9": (1024, 576), "landscape_4_3": (1024, 768),
    "square_hd": (1024, 1024), "square": (512, 512),
    "portrait_4_3": (768, 1024), "portrait_16_9": (576, 1024),
}

_LTX_CAMERA = ["none", "dolly_in", "dolly_out", "dolly_left", "dolly_right",
               "jib_up", "jib_down", "static"]

# $ за мегапиксель сгенерированного видео (ширина x высота x кадры)
_LTX_RATE_MP = {"quality": 0.001605, "distilled": 0.001205}
_LTX_MODELS = ["22b", "22b-distilled",
               "22B quality", "22B distilled (быстрее и дешевле)"]


def _ltx_frames(n):
    """LTX работает с кадрами вида 8k+1 — подгоняем ближайшее допустимое."""
    n = max(9, int(n))
    return int(round((n - 1) / 8.0)) * 8 + 1


def _ltx_dims(video_size, cw, ch, image=None):
    """Разрешение, из которого считается цена (и что уйдёт в video_size)."""
    if cw > 0 and ch > 0:
        return int(cw), int(ch)
    if video_size == "auto":
        if image is not None:
            try:
                return int(image.shape[2]), int(image.shape[1])  # (B,H,W,C)
            except Exception:
                pass
        return 1280, 720  # оценка: реальный размер выберет модель
    return _LTX_WH.get(video_size, (1024, 576))


_LTX_OUTPUT = {
    "mp4": "X264 (.mp4)",
    "webm": "VP9 (.webm)",
    "mov": "PRORES4444 (.mov)",
    "gif": "GIF (.gif)",
    "mp4 (H.264)": "X264 (.mp4)",
    "webm (VP9)": "VP9 (.webm)",
    "mov (ProRes 4444, без потерь)": "PRORES4444 (.mov)",
}
_LTX_OUTPUT_EXT = {"X264 (.mp4)": ".mp4", "VP9 (.webm)": ".webm",
                   "PRORES4444 (.mov)": ".mov", "GIF (.gif)": ".gif"}


def _ltx_num(args, key, value, sentinel=-1.0):
    """Кладёт число в args только если оно не равно «не трогать» (-1).
    Ноль у некоторых параметров LTX осмысленный, поэтому сентинел именно -1."""
    if value is not None and value > sentinel:
        args[key] = float(value)


def _ltx_flag(args, key, value):
    """Тумблер из трёх состояний: default / on / off."""
    if value == "on":
        args[key] = True
    elif value == "off":
        args[key] = False


def _ltx_advanced_inputs():
    """Продвинутые ручки денойзинга и сэмплера. ВСЕГДА добавляются в конец
    optional — иначе поедут widgets_values в уже сохранённых воркфлоу."""
    f = lambda tip, mx=20.0: ("FLOAT", {"default": -1.0, "min": -1.0, "max": mx,
                                        "step": 0.05, "tooltip": tip + " (-1 — по умолчанию модели)"})
    return {
        "use_multiscale": (["default", "on", "off"], {
            "default": "default",
            "tooltip": "многомасштабная генерация: лучше связность, дольше счёт"}),
        "use_restart_sampling": (["default", "on", "off"], {
            "default": "default",
            "tooltip": "подмешивание шума на каждом шаге: больше деталей, "
                       "но менее предсказуемо"}),
        "gradient_estimation_gamma": ("FLOAT", {
            "default": -1.0, "min": -1.0, "max": 10.0, "step": 0.1,
            "tooltip": "градиент денойзинга (по умолчанию 2). 0 — отключить "
                       "полностью, -1 — не трогать"}),
        "video_stg_scale": f("STG видео: пространственно-временная направляющая"),
        "video_rescaling_scale": f("баланс CFG/STG для видео (по умолчанию 0.7)", 1.0),
        "video_modality_scale": f("вес видео относительно звука (по умолчанию 3)"),
        "audio_cfg_scale": f("сила направляющей для звука (по умолчанию 7)"),
        "audio_stg_scale": f("STG звука"),
        "audio_rescaling_scale": f("баланс CFG/STG для звука (по умолчанию 0.7)", 1.0),
        "audio_modality_scale": f("вес звука относительно видео (по умолчанию 3)"),
        "distill_lora_first_pass_scale": f("distill-LoRA, первый проход (0.2)", 2.0),
        "distill_lora_second_pass_scale": f("distill-LoRA, следующие проходы (0.5)", 2.0),
        "video_output_type": (list(_LTX_OUTPUT), {
            "default": "mp4 (H.264)",
            "tooltip": "ProRes 4444 — для монтажа и композа без потерь "
                       "(файл в разы тяжелее)"}),
    }


def _ltx_apply_advanced(args, kw):
    """Переносит продвинутые параметры из kwargs в тело запроса."""
    _ltx_flag(args, "use_multiscale", kw.get("use_multiscale", "default"))
    _ltx_flag(args, "use_restart_sampling", kw.get("use_restart_sampling", "default"))
    _ltx_num(args, "gradient_estimation_gamma",
             kw.get("gradient_estimation_gamma", -1.0))
    for key in ("video_stg_scale", "video_rescaling_scale", "video_modality_scale",
                "audio_cfg_scale", "audio_stg_scale", "audio_rescaling_scale",
                "audio_modality_scale", "distill_lora_first_pass_scale",
                "distill_lora_second_pass_scale"):
        _ltx_num(args, key, kw.get(key, -1.0))
    out = _LTX_OUTPUT.get(kw.get("video_output_type", "mp4 (H.264)"), "X264 (.mp4)")
    if out != "X264 (.mp4)":
        args["video_output_type"] = out
    return _LTX_OUTPUT_EXT.get(out, ".mp4")


def _ltx_cost(w, h, frames, distilled):
    rate = _LTX_RATE_MP["distilled" if distilled else "quality"]
    return rate * (w * h * frames) / 1e6


class LTX23Video:
    """LTX-2.3 22B — видео со звуком и пользовательскими LoRA.

    Режим выбирается по подключённым входам: ничего — text-to-video,
    image — image-to-video (первый кадр), video — reference-to-video.
    LoRA-слоты работают во всех режимах (эндпоинт /lora подставляется сам).
    Цена: $0.001605 (quality) / $0.001205 (distilled) за мегапиксель
    ширина x высота x кадры."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "image": ("IMAGE", {"tooltip": "первый кадр -> image-to-video"}),
            "end_image": ("IMAGE", {"tooltip": "последний кадр (необязательно)"}),
            "video": ("VIDEO", {"tooltip": "видео-референс -> reference-to-video"}),
            "audio": ("AUDIO", {"tooltip": "своя звуковая дорожка (для режима с видео)"}),
            "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
            "custom_width": ("INT", {"default": 0, "min": 0, "max": 3840, "step": 8,
                                     "tooltip": "0 — брать пресет video_size"}),
            "custom_height": ("INT", {"default": 0, "min": 0, "max": 3840, "step": 8}),
            "num_inference_steps": ("INT", {
                "default": 0, "min": 0, "max": 60,
                "tooltip": "0 — по умолчанию модели (40 у quality)"}),
            "video_cfg_scale": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 20.0,
                                          "step": 0.1, "tooltip": "0 — по умолчанию"}),
            "image_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0,
                                         "step": 0.05}),
            "video_strength": ("FLOAT", {
                "default": 1.0, "min": 0.0, "max": 1.0, "step": 0.05,
                "tooltip": "сила привязки к видео-референсу; меньше — больше свободы"}),
            "camera_lora": (_LTX_CAMERA, {"default": "none",
                                          "tooltip": "встроенная LoRA движения камеры"}),
            "camera_lora_scale": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 2.0,
                                            "step": 0.05}),
            "acceleration": (["default", "none", "regular", "high", "full"],
                             {"default": "default"}),
            "scheduler": (["default", "ltx2", "linear_quadratic", "beta"],
                          {"default": "default"}),
            "video_quality": (["high", "maximum", "medium", "low"], {"default": "high"}),
            "enable_prompt_expansion": ("BOOLEAN", {"default": True}),
            "enable_safety_checker": ("BOOLEAN", {"default": True}),
        }
        opt.update(_lora_slot_inputs(3))
        opt.update(_ltx_advanced_inputs())
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "model": (_LTX_MODELS, {"default": _LTX_MODELS[0]}),
                "num_frames": ("INT", {
                    "default": 121, "min": 9, "max": 481, "step": 8,
                    "tooltip": "121 кадр @24 fps = ~5 с. Округляется до 8k+1"}),
                "fps": ("INT", {"default": 24, "min": 8, "max": 60}),
                "video_size": (_LTX_SIZES, {"default": "auto"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
            "optional": opt,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/LTX"

    def generate(self, prompt, model, num_frames=121, fps=24, video_size="auto",
                 generate_audio=True, seed=-1, image=None, end_image=None,
                 video=None, audio=None, negative_prompt="",
                 custom_width=0, custom_height=0, num_inference_steps=0,
                 video_cfg_scale=0.0, image_strength=1.0, video_strength=1.0,
                 camera_lora="none", camera_lora_scale=1.0,
                 acceleration="default", scheduler="default",
                 video_quality="high", enable_prompt_expansion=True,
                 enable_safety_checker=True, **kw):
        _require_deps()
        distilled = "distilled" in model
        loras = _build_loras(kw, 3)
        frames = _ltx_frames(num_frames)

        args = {
            "prompt": prompt,
            "num_frames": frames,
            "fps": float(fps),
            "generate_audio": bool(generate_audio),
            "video_quality": video_quality,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if custom_width > 0 and custom_height > 0:
            args["video_size"] = {"width": int(custom_width), "height": int(custom_height)}
        elif video_size != "auto":
            args["video_size"] = video_size
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        if num_inference_steps > 0:
            args["num_inference_steps"] = int(num_inference_steps)
        if video_cfg_scale > 0:
            args["video_cfg_scale"] = float(video_cfg_scale)
        if acceleration != "default":
            args["acceleration"] = acceleration
        if scheduler != "default":
            args["scheduler"] = scheduler
        if camera_lora != "none":
            args["camera_lora"] = camera_lora
            args["camera_lora_scale"] = float(camera_lora_scale)
        if loras:
            args["loras"] = loras
        ext = _ltx_apply_advanced(args, kw)
        _seed_arg(args, seed)

        base = "fal-ai/ltx-2.3-22b" + ("/distilled" if distilled else "")
        if video is not None:
            args["video_url"] = _upload_video_input(video, "видео-референс",
                                                    min_duration=0.0)[0]
            args["video_strength"] = float(video_strength)
            task = "/reference-video-to-video"
            if audio is not None:
                args["audio_url"] = _upload_audio_input(audio)
            if image is not None:
                args["image_url"] = _upload_image_input(image, 1)[0]
        elif image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            args["image_strength"] = float(image_strength)
            task = "/image-to-video"
        else:
            task = "/text-to-video"
        if end_image is not None:
            args["end_image_url"] = _upload_image_input(end_image, 1)[0]
        endpoint = base + task + ("/lora" if loras else "")

        w, h = _ltx_dims(video_size, custom_width, custom_height, image)
        secs = frames / max(fps, 1)
        print(f"[fal {endpoint}] {w}x{h}, {frames} кадров (~{secs:.1f} с), "
              f"LoRA: {len(loras)} шт, ориентировочная стоимость "
              f"~${_ltx_cost(w, h, frames, distilled):.2f}")
        result = _run_request(endpoint, args, est_seconds=secs * 25 + 40)
        url = ((result or {}).get("video") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(url, "ltx23", ext)


class LTX23ExtendVideo:
    """LTX-2.3 Extend — продолжает существующее видео вперёд или назад,
    с поддержкой LoRA. Берёт последние (или первые) num_context_frames кадров
    как контекст и дорисовывает num_frames кадров."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
            "extend_direction": (["forward", "backward"], {
                "default": "forward",
                "tooltip": "forward — продолжить с конца, backward — дорисовать начало"}),
            "num_context_frames": ("INT", {
                "default": 25, "min": 1, "max": 121,
                "tooltip": "сколько кадров исходника взять как контекст"}),
            "frames_per_second": ("INT", {"default": 24, "min": 8, "max": 60}),
            "num_inference_steps": ("INT", {"default": 0, "min": 0, "max": 60,
                                            "tooltip": "0 — по умолчанию (15)"}),
            "guidance_scale": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 20.0,
                                         "step": 0.1, "tooltip": "0 — по умолчанию (1)"}),
            "video_quality": (["high", "maximum", "medium", "low"], {"default": "high"}),
            "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
        }
        opt.update(_lora_slot_inputs(3))
        opt.update(_ltx_advanced_inputs())
        return {
            "required": {
                "video": ("VIDEO",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "num_frames": ("INT", {
                    "default": 121, "min": 9, "max": 481, "step": 8,
                    "tooltip": "сколько кадров сгенерировать (с учётом контекста)"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
            },
            "optional": opt,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "extend"
    CATEGORY = "fal/LTX"

    def extend(self, video, prompt, num_frames=121, generate_audio=True,
               negative_prompt="", extend_direction="forward",
               num_context_frames=25, frames_per_second=24,
               num_inference_steps=0, guidance_scale=0.0,
               video_quality="high", seed=-1, **kw):
        _require_deps()
        loras = _build_loras(kw, 3)
        frames = _ltx_frames(num_frames)
        url_in, dur, w, h = _upload_video_input(video, "видео", min_duration=0.0)
        args = {
            "video_url": url_in,
            "prompt": prompt,
            "num_frames": frames,
            "num_context_frames": int(num_context_frames),
            "extend_direction": extend_direction,
            "frames_per_second": int(frames_per_second),
            "generate_audio": bool(generate_audio),
            "video_quality": video_quality,
        }
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        if num_inference_steps > 0:
            args["num_inference_steps"] = int(num_inference_steps)
        if guidance_scale > 0:
            args["guidance_scale"] = float(guidance_scale)
        if loras:
            args["loras"] = loras
        ext = _ltx_apply_advanced(args, kw)
        _seed_arg(args, seed)

        endpoint = "fal-ai/ltx-2.3-quality/extend-video" + ("/lora" if loras else "")
        secs = frames / max(frames_per_second, 1)
        cost = _ltx_cost(w or 1280, h or 720, frames, False)
        print(f"[fal {endpoint}] {extend_direction}, +{frames} кадров (~{secs:.1f} с), "
              f"LoRA: {len(loras)} шт, ориентировочная стоимость ~${cost:.2f}")
        result = _run_request(endpoint, args, est_seconds=secs * 25 + 40)
        url = ((result or {}).get("video") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(url, "ltx23_extend", ext)


class LTX23Reframe:
    """LTX-2.3 Reframe — меняет соотношение сторон видео, дорисовывая кадр
    (вертикаль из горизонтали и наоборот). Максимум 60 секунд исходника."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "aspect_ratio": (["9:16", "16:9", "1:1", "4:5", "5:4"],
                                 {"default": "9:16"}),
                "resolution": (["1080p", "720p"], {"default": "1080p"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "reframe"
    CATEGORY = "fal/LTX"

    def reframe(self, video, aspect_ratio="9:16", resolution="1080p"):
        _require_deps()
        url_in, dur, w, h = _upload_video_input(video, "видео", min_duration=0.0)
        if dur is not None and dur > 60:
            raise RuntimeError(
                f"Reframe принимает максимум 60 с, а на входе {dur:.1f} с — "
                f"нарежь видео короче.")
        args = {"video_url": url_in, "aspect_ratio": aspect_ratio,
                "resolution": resolution}
        print(f"[fal fal-ai/ltx-2.3/reframe] {aspect_ratio} @ {resolution}"
              + (f", исходник {dur:.1f} с" if dur else ""))
        result = _run_request("fal-ai/ltx-2.3/reframe", args,
                              est_seconds=(dur or 5) * 20 + 40)
        url = ((result or {}).get("video") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(url, "ltx23_reframe")


# ---------------------------------------------------------------------------
# MiniMax H3 (Hailuo 3.0): text/image-to-video + мультимодальный reference,
# нативное стерео-аудио, открытые веса -> поддержка пользовательских LoRA
# ---------------------------------------------------------------------------

_H3_RES = ["2K", "768P", "4K"]
_H3_ASPECTS = ["16:9", "21:9", "4:3", "1:1", "3:4", "9:16"]
# $ за секунду видео по разрешению
_H3_RATE = {"768P": 0.08, "2K": 0.13, "4K": 0.16}


def _h3_cost(resolution, duration):
    return _H3_RATE.get(resolution, 0.13) * max(1, int(duration))


_H3_FPS = 24  # частота у H3 фиксированная


_H3_FRAMES_INPUT = ("INT", {
    "default": 0, "min": 0, "max": 400,
    "tooltip": "0 — не использовать. Длительность в кадрах: пересчитывается в "
               "секунды по 24 fps и округляется. API принимает только целые "
               "секунды, поэтому точного совпадения с плейтом может не быть — "
               "нода напишет в лог, сколько кадров получится на самом деле"})


def _h3_duration(duration, duration_override, duration_frames=0):
    """Секунды для H3. Приоритет: duration_override (провод, секунды) ->
    duration_frames (кадры при 24 fps) -> виджет duration. Лимит 5..15 с."""
    frames = int(duration_frames or 0)
    from_frames = False
    if duration_override is not None and duration_override > 0:
        duration = int(round(duration_override))
        if frames > 0:
            print("[fal H3] заданы и duration_override, и duration_frames — "
                  "беру duration_override (секунды)")
    elif frames > 0:
        duration = int(round(frames / _H3_FPS))
        from_frames = True
    dur = max(5, min(15, int(duration)))
    if from_frames:
        out = dur * _H3_FPS
        if out == frames:
            print(f"[fal H3] {frames} кадров = ровно {dur} с при {_H3_FPS} fps")
        else:
            word = "короче" if out < frames else "длиннее"
            print(f"[fal H3] запрошено {frames} кадров -> {dur} с = {out} кадров "
                  f"при {_H3_FPS} fps, это на {abs(out - frames)} кадр(ов) {word}. "
                  f"API принимает только целые секунды — подрежь результат в "
                  f"монтаже или возьми на секунду больше с запасом")
    return dur


def _h3_collect_refs(images, videos, audios,
                     image_urls="", video_refs="", audio_refs=""):
    """Сборка мультимодальных референсов H3 / H3 Max в три массива URL.
    Лимиты одинаковые у обеих моделей: до 9 картинок, до 3 видео и до 3 аудио,
    всего не больше 12 файлов; видео суммарно не длиннее 15 с; аудио не может
    быть единственным референсом."""
    img_urls = []
    for img in images:
        if img is not None and len(img_urls) < 9:
            img_urls += _upload_image_input(img, 9 - len(img_urls))
    img_urls += _resolve_media_list(image_urls, 9 - len(img_urls))

    vid_urls, vid_total = [], 0.0
    for i, vid in enumerate(videos, 1):
        if vid is not None and len(vid_urls) < 3:
            url, d, _, _ = _upload_video_input(vid, label=f"video_{i}")
            if d:
                vid_total += d
            vid_urls.append(url)
    if vid_total > 15.0:
        raise RuntimeError(
            f"Суммарная длительность референс-видео {vid_total:.1f} с — "
            f"больше лимита H3 (2–15 с суммарно). Подрежь ролики.")
    vid_urls += _resolve_media_list(video_refs, 3 - len(vid_urls))

    aud_urls = []
    for aud in audios:
        if aud is not None and len(aud_urls) < 3:
            aud_urls.append(_upload_audio_input(aud))
    aud_urls += _resolve_media_list(audio_refs, 3 - len(aud_urls))

    if not img_urls and not vid_urls:
        raise RuntimeError(
            "H3 не принимает аудио как единственный референс: подключи "
            "хотя бы одну картинку или видео." if aud_urls else
            "Не задано ни одного референса — подключи картинку, видео "
            "или укажи ссылки в image_urls / video_refs.")
    total = len(img_urls) + len(vid_urls) + len(aud_urls)
    if total > 12:
        raise RuntimeError(
            f"Всего референсов {total}, а H3 принимает максимум 12 файлов "
            f"(из них до 9 картинок, до 3 видео и до 3 аудио).")
    return img_urls, vid_urls, aud_urls


class MinimaxH3Video:
    """MiniMax H3 (Hailuo 3.0) — 24 fps, до 4K, нативное стерео-аудио
    (музыка, диалоги, фоли, эмбиенс) прямо из промпта.

    Без картинки — text-to-video. С подключённой image — image-to-video,
    end_image задаёт последний кадр (генерация между двумя ключевыми кадрами);
    в этом режиме пропорции берутся из картинки, а не из aspect_ratio.
    Веса модели открытые, поэтому работают пользовательские LoRA.
    Цена: $0.08/с (768P), $0.13/с (2K), $0.16/с (4K)."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "image": ("IMAGE", {"tooltip": "первый кадр -> image-to-video"}),
            "end_image": ("IMAGE", {"tooltip": "последний кадр (нужна image)"}),
            "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            "enable_prompt_expansion": ("BOOLEAN", {
                "default": True,
                "tooltip": "расширение промпта через VLM: помогает коротким "
                           "описаниям, мешает точным"}),
            "enable_safety_checker": ("BOOLEAN", {"default": True}),
            "duration_override": DURATION_OVERRIDE_INPUT,
        }
        opt.update(_lora_slot_inputs(3))
        opt["duration_frames"] = _H3_FRAMES_INPUT
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "звук описывается здесь же: музыка, реплики, "
                               "шумы. Для длинных сцен помогает тайминг "
                               "вида «[0–2 s] ...»"}),
                "duration": ("INT", {"default": 5, "min": 5, "max": 15}),
                "resolution": (_H3_RES, {"default": "2K"}),
                "aspect_ratio": (_H3_ASPECTS, {
                    "default": "16:9",
                    "tooltip": "игнорируется в режиме image-to-video — "
                               "пропорции берутся из картинки"}),
            },
            "optional": opt,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, prompt, duration=5, resolution="2K", aspect_ratio="16:9",
                 image=None, end_image=None, seed=-1,
                 enable_prompt_expansion=True, enable_safety_checker=True,
                 duration_override=0.0, duration_frames=0, **kw):
        _require_deps()
        loras = _build_loras(kw, 3)
        dur = _h3_duration(duration, duration_override, duration_frames)
        args = {
            "prompt": prompt,
            "duration": dur,
            "resolution": resolution,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if loras:
            args["loras"] = loras
        _seed_arg(args, seed)

        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            task = "image-to-video"
        else:
            if end_image is not None:
                raise RuntimeError(
                    "end_image задаёт последний кадр и работает только вместе "
                    "с image — подключи стартовый кадр во вход image.")
            args["aspect_ratio"] = aspect_ratio
            task = "text-to-video"
        endpoint = f"minimax/h3/{task}" + ("/lora" if loras else "")

        print(f"[fal {endpoint}] {resolution}, {dur} с, LoRA: {len(loras)} шт, "
              f"ориентировочная стоимость ~${_h3_cost(resolution, dur):.2f}")
        result = _run_request(endpoint, args, est_seconds=dur * 20 + 40)
        url = ((result or {}).get("video") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(url, "minimax_h3")


class MinimaxH3Reference:
    """MiniMax H3 Reference-to-Video — мультимодальные референсы: до 9 картинок,
    до 3 видео и до 3 аудио (всего не больше 12 файлов).

    В промпте на них ссылаются как «Image 1», «Video 1», «Audio 1» — нумерация
    идёт по порядку: сначала входы image_1..image_4, затем строки image_urls.
    Видео и аудио — по 2–15 с каждое, суммарно не больше 15 с. Аудио не может
    быть единственным референсом. Типовые задачи: перенос движения с плейта,
    замена хромакея, клонирование голоса на персонажа."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "image_1": ("IMAGE",), "image_2": ("IMAGE",),
            "image_3": ("IMAGE",), "image_4": ("IMAGE",),
            "video_1": ("VIDEO",), "video_2": ("VIDEO",), "video_3": ("VIDEO",),
            "audio_1": ("AUDIO",), "audio_2": ("AUDIO",), "audio_3": ("AUDIO",),
            # однострочные: несколько ссылок разделяются запятой
            "image_urls": ("STRING", {"default": "", "tooltip":
                                      "ссылки или пути, через запятую"}),
            "video_refs": ("STRING", {"default": "", "tooltip":
                                      "ссылки или пути, через запятую"}),
            "audio_refs": ("STRING", {"default": "", "tooltip":
                                      "ссылки или пути, через запятую"}),
            "enable_prompt_expansion": ("BOOLEAN", {"default": True}),
            "enable_safety_checker": ("BOOLEAN", {"default": True}),
            "duration_override": DURATION_OVERRIDE_INPUT,
        }
        opt.update(_lora_slot_inputs(3))
        opt["duration_frames"] = _H3_FRAMES_INPUT
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "дай каждому референсу роль: «Image 1 — костюм», "
                               "«Video 1 — движение камеры»"}),
                "duration": ("INT", {"default": 5, "min": 5, "max": 15}),
                "resolution": (_H3_RES, {"default": "2K"}),
                "aspect_ratio": (["adaptive"] + _H3_ASPECTS, {
                    "default": "adaptive",
                    "tooltip": "adaptive — взять пропорции из референсов"}),
            },
            "optional": opt,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, prompt, duration=5, resolution="2K",
                 aspect_ratio="adaptive",
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="",
                 enable_prompt_expansion=True, enable_safety_checker=True,
                 duration_override=0.0, duration_frames=0, **kw):
        _require_deps()
        loras = _build_loras(kw, 3)
        dur = _h3_duration(duration, duration_override, duration_frames)

        img_urls, vid_urls, aud_urls = _h3_collect_refs(
            (image_1, image_2, image_3, image_4),
            (video_1, video_2, video_3), (audio_1, audio_2, audio_3),
            image_urls, video_refs, audio_refs)

        args = {
            "prompt": prompt,
            "duration": dur,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if img_urls:
            args["reference_image_urls"] = img_urls
        if vid_urls:
            args["reference_video_urls"] = vid_urls
        if aud_urls:
            args["reference_audio_urls"] = aud_urls
        if loras:
            args["loras"] = loras

        endpoint = "minimax/h3/reference-to-video" + ("/lora" if loras else "")
        print(f"[fal {endpoint}] {resolution}, {dur} с, референсы: "
              f"{len(img_urls)} картинок / {len(vid_urls)} видео / "
              f"{len(aud_urls)} аудио, LoRA: {len(loras)} шт, "
              f"ориентировочная стоимость ~${_h3_cost(resolution, dur):.2f}")
        result = _run_request(endpoint, args, est_seconds=dur * 20 + 40)
        url = ((result or {}).get("video") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(url, "minimax_h3_ref")


# ---------------------------------------------------------------------------
# MiniMax H3 Max — пост-тренированный fal вариант H3: сильнее следует промпту,
# быстрее реального времени. Turbo — ещё быстрее и вдвое дешевле.
# ---------------------------------------------------------------------------

_H3MAX_RES = ["768P", "480P"]
_H3MAX_MODELS = ["max", "turbo", "H3 Max", "H3 Max Turbo (быстрее и вдвое дешевле)"]
_H3MAX_EXPANSION = ["balanced", "quality"]
_H3MAX_ASPECTS = _H3_ASPECTS

# $ за секунду видео (базовый тариф после стартовой промо-скидки)
_H3MAX_RATE = {
    "max": {"480P": 0.05, "768P": 0.08},
    "turbo": {"480P": 0.025, "768P": 0.04},
}

# у H3 Max, в отличие от H3, есть ещё и текст раскрытого промпта на выходе
_H3MAX_RETURN_TYPES = RETURN_TYPES + ("STRING",)
_H3MAX_RETURN_NAMES = RETURN_NAMES + ("expanded_prompt",)


def _h3max_tier(model):
    return "turbo" if "turbo" in str(model).lower() else "max"


def _h3max_cost(model, resolution, duration):
    table = _H3MAX_RATE[_h3max_tier(model)]
    return table.get(resolution, table["768P"]) * max(1, int(duration))


def _h3max_finish(result, prefix, endpoint):
    """Общий разбор ответа H3 Max: видео + раскрытый промпт."""
    url = ((result or {}).get("video") or {}).get("url")
    if not url:
        raise RuntimeError(f"fal не вернул видео: {result}")
    expanded = (result or {}).get("expanded_prompt") or ""
    if expanded:
        print(f"[fal {endpoint}] промпт после раскрытия: {expanded[:300]}"
              f"{'…' if len(expanded) > 300 else ''}")
    timings = (result or {}).get("timings")
    if timings:
        print(f"[fal {endpoint}] тайминги: {timings}")
    return _finish(url, prefix) + (expanded,)


class MinimaxH3MaxVideo:
    """MiniMax H3 Max — пост-тренированный fal вариант H3: лучше следует
    промпту и аккуратнее по картинке, считается быстрее реального времени
    (5 с в 768P — за пару секунд). Звук синхронный, как у обычного H3.

    Без картинки — text-to-video, с подключённой image — image-to-video,
    end_image задаёт последний кадр. В режиме с картинкой пропорции берутся
    из неё, aspect_ratio не отправляется.

    Отличия от обычного H3: только 480P и 768P (нет 2K/4K), нет поддержки
    LoRA, вместо тумблера расширения промпта — режим balanced/quality.
    Цена: $0.05/$0.08 за секунду (480P/768P), Turbo — вдвое дешевле."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "звук описывается здесь же: музыка, реплики, шумы"}),
                "model": (_H3MAX_MODELS, {"default": _H3MAX_MODELS[0]}),
                "duration": ("INT", {"default": 5, "min": 5, "max": 15}),
                "resolution": (_H3MAX_RES, {"default": "768P"}),
                "aspect_ratio": (_H3MAX_ASPECTS, {
                    "default": "16:9",
                    "tooltip": "игнорируется в режиме image-to-video — "
                               "пропорции берутся из картинки"}),
                "prompt_expansion_mode": (_H3MAX_EXPANSION, {
                    "default": "balanced",
                    "tooltip": "balanced — раскрытие промпта за ~1 с; "
                               "quality — тщательнее, но добавляет ~30 с"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр -> image-to-video"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр (нужна image)"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
                "duration_override": DURATION_OVERRIDE_INPUT,
                "duration_frames": _H3_FRAMES_INPUT,
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, prompt, model=_H3MAX_MODELS[0], duration=5,
                 resolution="768P", aspect_ratio="16:9",
                 prompt_expansion_mode="balanced", image=None, end_image=None,
                 seed=-1, enable_safety_checker=True,
                 duration_override=0.0, duration_frames=0):
        _require_deps()
        dur = _h3_duration(duration, duration_override, duration_frames)
        args = {
            "prompt": prompt,
            "duration": dur,
            "resolution": resolution,
            "prompt_expansion_mode": prompt_expansion_mode,
            "enable_safety_checker": bool(enable_safety_checker),
        }
        _seed_arg(args, seed)

        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            task = "image-to-video"
        else:
            if end_image is not None:
                raise RuntimeError(
                    "end_image задаёт последний кадр и работает только вместе "
                    "с image — подключи стартовый кадр во вход image.")
            args["aspect_ratio"] = aspect_ratio
            task = "text-to-video"
        base = "minimax/h3-max-turbo" if _h3max_tier(model) == "turbo" else "minimax/h3-max"
        endpoint = f"{base}/{task}"

        print(f"[fal {endpoint}] {resolution}, {dur} с, "
              f"раскрытие промпта: {prompt_expansion_mode}, ориентировочная "
              f"стоимость ~${_h3max_cost(model, resolution, dur):.2f}")
        result = _run_request(endpoint, args, est_seconds=max(20, dur * 2 + 10))
        return _h3max_finish(result, "minimax_h3max", endpoint)


class MinimaxH3MaxReference:
    """MiniMax H3 Max Reference-to-Video — мультимодальные референсы на
    пост-тренированной модели: до 9 картинок, до 3 видео и до 3 аудио
    (всего не больше 12 файлов).

    В промпте на них ссылаются как «Image 1», «Video 1», «Audio 1» — нумерация
    идёт по порядку: сначала входы image_1..image_4, затем строки image_urls.
    Видео и аудио — по 2–15 с каждое. Аудио не может быть единственным
    референсом. У Turbo этого режима нет, только у обычного H3 Max."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "дай каждому референсу роль: «Image 1 — костюм», "
                               "«Video 1 — движение камеры»"}),
                "duration": ("INT", {"default": 5, "min": 5, "max": 15}),
                "resolution": (_H3MAX_RES, {"default": "768P"}),
                "aspect_ratio": (["adaptive"] + _H3MAX_ASPECTS, {
                    "default": "adaptive",
                    "tooltip": "adaptive — взять пропорции из референсов"}),
                "prompt_expansion_mode": (_H3MAX_EXPANSION, {
                    "default": "balanced",
                    "tooltip": "quality тщательнее, но добавляет ~30 с"}),
            },
            "optional": {
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "video_1": ("VIDEO",), "video_2": ("VIDEO",), "video_3": ("VIDEO",),
                "audio_1": ("AUDIO",), "audio_2": ("AUDIO",), "audio_3": ("AUDIO",),
                "image_urls": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "video_refs": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "audio_refs": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
                "duration_override": DURATION_OVERRIDE_INPUT,
                "duration_frames": _H3_FRAMES_INPUT,
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, prompt, duration=5, resolution="768P",
                 aspect_ratio="adaptive", prompt_expansion_mode="balanced",
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="", seed=-1,
                 enable_safety_checker=True, duration_override=0.0,
                 duration_frames=0):
        _require_deps()
        dur = _h3_duration(duration, duration_override, duration_frames)
        img_urls, vid_urls, aud_urls = _h3_collect_refs(
            (image_1, image_2, image_3, image_4),
            (video_1, video_2, video_3), (audio_1, audio_2, audio_3),
            image_urls, video_refs, audio_refs)

        args = {
            "prompt": prompt,
            "duration": dur,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "prompt_expansion_mode": prompt_expansion_mode,
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if img_urls:
            args["reference_image_urls"] = img_urls
        if vid_urls:
            args["reference_video_urls"] = vid_urls
        if aud_urls:
            args["reference_audio_urls"] = aud_urls
        _seed_arg(args, seed)

        endpoint = "minimax/h3-max/reference-to-video"
        print(f"[fal {endpoint}] {resolution}, {dur} с, референсы: "
              f"{len(img_urls)} картинок / {len(vid_urls)} видео / "
              f"{len(aud_urls)} аудио, ориентировочная стоимость "
              f"~${_h3max_cost('H3 Max', resolution, dur):.2f}")
        result = _run_request(endpoint, args, est_seconds=max(20, dur * 2 + 10))
        return _h3max_finish(result, "minimax_h3max_ref", endpoint)


# ---------------------------------------------------------------------------
# MiniMax H3 Max Relight — переосвещение готового видео по сфере со светом
# ---------------------------------------------------------------------------

_RELIGHT_RES = ["768P", "480P", "1080P", "2K"]
_RELIGHT_ASPECTS = ["adaptive"] + _H3_ASPECTS
# $ за секунду подготовленного видео; 1080P и 2K — латентный апскейл из 768P
_RELIGHT_RATE = {"480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.32}
_RELIGHT_FPS = 24
_RELIGHT_MIN_FRAMES = 56          # 17*3 + 5, около 2.33 с
_RELIGHT_MAX_SECONDS = 15.0


def _relight_frames(src_frames_24):
    """Сколько кадров останется после подготовки fal: длина обрезается
    с конца до ближайшего снизу числа вида 17n+5."""
    if src_frames_24 < 5:
        return 0
    return (src_frames_24 - 5) // 17 * 17 + 5


def _resolve_image_ref(image, url_text, what):
    """IMAGE-вход или строка (URL / локальный путь) -> URL в fal storage."""
    if image is not None:
        return _upload_image_input(image, 1)[0]
    refs = _resolve_media_list(url_text, 1)
    if refs:
        return refs[0]
    raise RuntimeError(f"Нет {what}: подключи IMAGE или укажи ссылку/путь.")


class MinimaxH3MaxRelight:
    """MiniMax H3 Max Relight — переосвещает готовое видео по картинке сферы
    с нужным светом: цвет, направление, мягкость теней. Люди, движение,
    камера и звук остаются как были. Промпта нет — описание кадра модель
    пишет сама (вернётся в expanded_prompt).

    Сфера: подключи IMAGE (например, рендер GPT Image) или дай ссылку/путь
    в sphere_url. Удобно собрать её в Lighting studio на странице модели
    у fal (сфера под камерой 45°) и скачать.

    Тайминг: fal приводит видео к 24 fps и обрезает с конца до 17n+5
    кадров (минимум 56, около 2.33 с; исходник до 15 с). Нода считает это
    заранее и пишет в лог, сколько кадров вернётся.
    Цена: $0.05 / $0.08 / $0.16 / $0.32 за секунду (480P / 768P / 1080P / 2K);
    1080P и 2K — латентный апскейл из 768P."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO", {"tooltip": "исходник до 15 с; на выходе "
                                               "будет 24 fps"}),
                "resolution": (_RELIGHT_RES, {
                    "default": "768P",
                    "tooltip": "480P и 768P — нативно; 1080P и 2K — "
                               "латентный апскейл из 768P, в 2 и 4 раза дороже"}),
                "aspect_ratio": (_RELIGHT_ASPECTS, {
                    "default": "adaptive",
                    "tooltip": "adaptive — как у исходника (сам fal по "
                               "умолчанию ставит 16:9)"}),
            },
            "optional": {
                "light_sphere": ("IMAGE", {
                    "tooltip": "сфера с целевым светом; берётся первый кадр"}),
                "sphere_url": ("STRING", {
                    "default": "",
                    "tooltip": "ссылка или путь к картинке сферы, если "
                               "light_sphere не подключён"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "relight"
    CATEGORY = "fal/MiniMax"

    def relight(self, video, resolution="768P", aspect_ratio="adaptive",
                light_sphere=None, sphere_url="", seed=-1,
                enable_safety_checker=True):
        _require_deps()
        endpoint = "minimax/h3-max/relight"
        # сфера первой: если её нет, видео даже не загружаем
        if light_sphere is None and not _split_media_refs(sphere_url):
            raise RuntimeError(
                "Нет сферы со светом: подключи IMAGE во вход light_sphere "
                "или укажи ссылку/путь в sphere_url.")

        url, dur, w, h, src_fps = _upload_video_input_ex(
            video, label="видео для переосвещения", min_duration=None)

        est = dur or 5.0
        if dur is not None:
            if dur > _RELIGHT_MAX_SECONDS + 0.05:
                raise RuntimeError(
                    f"Видео {dur:.2f} с, а Relight принимает до 15 с. "
                    f"Обрежь ролик, например нодой trim в VideoHelperSuite.")
            # округление: длительность контейнера бывает чуть меньше n/fps
            src24 = int(round(dur * _RELIGHT_FPS))
            out_frames = _relight_frames(src24)
            if out_frames < _RELIGHT_MIN_FRAMES:
                raise RuntimeError(
                    f"Видео слишком короткое: {dur:.2f} с = {src24} кадров при "
                    f"24 fps, а нужно минимум {_RELIGHT_MIN_FRAMES} (около "
                    f"2.33 с).")
            est = out_frames / _RELIGHT_FPS
            lost = src24 - out_frames
            print(f"[fal {endpoint}] исходник {dur:.2f} с"
                  + (f", {src_fps:g} fps" if src_fps else "")
                  + (f", {w}x{h}" if w and h else "")
                  + f" -> {src24} кадров при 24 fps -> вернётся {out_frames} "
                  f"кадров ({est:.2f} с)"
                  + (f", обрезано с конца {lost}" if lost else ""))
            if src_fps and abs(src_fps - _RELIGHT_FPS) > 0.01:
                print(f"[fal] ВНИМАНИЕ: исходник {src_fps:g} fps, fal пересчитает "
                      f"его в 24 fps (кадры будут выброшены или повторены). Для "
                      f"покадровой подстановки в композ приведи исходник к 24 fps "
                      f"заранее")
        else:
            print(f"[fal {endpoint}] длительность исходника прочитать не удалось "
                  f"— число кадров на выходе заранее неизвестно")

        args = {
            "video_url": url,
            "reference_image_url": _resolve_image_ref(
                light_sphere, sphere_url, "сферы со светом"),
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "enable_safety_checker": bool(enable_safety_checker),
        }
        _seed_arg(args, seed)

        rate = _RELIGHT_RATE.get(resolution, 0.08)
        print(f"[fal {endpoint}] {resolution}, {aspect_ratio}, ориентировочная "
              f"стоимость ~${rate * est:.2f}")
        result = _run_request(endpoint, args, est_seconds=max(30, int(est * 6) + 20))

        caption = (result or {}).get("initial_caption") or ""
        if caption:
            print(f"[fal {endpoint}] подпись модели: {caption[:300]}"
                  f"{'…' if len(caption) > 300 else ''}")
        if (result or {}).get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}")
        res = _h3max_finish(result, "minimax_h3max_relight", endpoint)
        try:
            import av
            with av.open(res[2]) as c:
                v = c.streams.video[0]
                n = v.frames or None
                fps = float(v.average_rate) if v.average_rate else None
            if n or fps:
                print(f"[fal {endpoint}] результат: "
                      + (f"{n} кадров" if n else "")
                      + (f", {fps:g} fps" if fps else ""))
        except Exception:
            pass
        return res



# ---------------------------------------------------------------------------
# MiniMax H3 Max — Reframe и Recast
# ---------------------------------------------------------------------------

_REFRAME_RATE = {"480p": 0.05, "768p": 0.08}  # 1080p fal не публикует


class MinimaxH3MaxReframe:
    """MiniMax H3 Max Reframe — переводит видео в другое соотношение сторон:
    исходник вписывается в новый кадр целиком, недостающее дорисовывается.
    Таймлайн и звук сохраняются. Исходник 0.25–300 с; длинные режутся на
    перекрывающиеся окна, и перекрытия тоже оплачиваются.
    Цена: $0.05/с (480p), $0.08/с (768p); 1080p — апскейл из 768p, тариф
    fal не опубликован."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "aspect_ratio": (["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "9:21"],
                                 {"default": "16:9"}),
                "resolution": (["768p", "480p", "1080p"], {
                    "default": "768p",
                    "tooltip": "1080p — латентный апскейл из 768p"}),
            },
            "optional": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "что дорисовать вокруг; пусто — fal опишет "
                               "исходник сам"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "reframe"
    CATEGORY = "fal/MiniMax"

    def reframe(self, video, aspect_ratio="16:9", resolution="768p", prompt="",
                seed=-1, enable_safety_checker=True):
        _require_deps()
        endpoint = "minimax/h3-max/reframe-video"
        url, dur, w, h, _ = _upload_video_input_ex(
            video, label="видео для reframe", min_duration=None)
        if dur is not None and not 0.25 <= dur <= 300.05:
            raise RuntimeError(f"Видео {dur:.2f} с, а Reframe принимает 0.25–300 с")
        args = {
            "video_url": url,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if prompt.strip():
            args["prompt"] = prompt.strip()
        _seed_arg(args, seed)

        est = dur or 5.0
        rate = _REFRAME_RATE.get(resolution, _REFRAME_RATE["768p"])
        cost = (f"~${rate * est:.2f}" if resolution in _REFRAME_RATE
                else f"от ${rate * est:.2f} (тариф 1080p fal не публикует)")
        print(f"[fal {endpoint}] "
              + (f"{w}x{h} -> " if w and h else "")
              + f"{aspect_ratio} {resolution}, {est:.1f} с, ориентировочная "
              f"стоимость {cost}"
              + (" + перекрытия окон" if est > 15 else ""))
        result = _run_request(endpoint, args, est_seconds=max(60, int(est * 10) + 60))
        if (result or {}).get("placement"):
            print(f"[fal {endpoint}] исходник в кадре: {result['placement']}")
        return _h3max_finish(result, "minimax_h3max_reframe", endpoint)


_RECAST_RATE = {"768P": 0.30, "1080P": 0.45}


class MinimaxH3MaxRecast:
    """MiniMax H3 Max Recast — заменяет людей в видео на людей с фото.
    По умолчанию reference_1… заменяют главных людей слева направо во всех
    планах, где они есть; иначе — укажи в prompt, кто кем становится.
    Движение, жесты, камера, монтаж и звук сохраняются.
    Исходник 5–30 с, ни один план не длиннее 15 с.
    Цена: $0.30/с (768P), $0.45/с (1080P), референсы бесплатно."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "reference_1": ("IMAGE", {"tooltip": "фото первого человека "
                                                     "(слева в кадре)"}),
                "resolution": (["1080P", "768P"], {"default": "1080P"}),
            },
            "optional": {
                "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",),
                "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "кто кем становится, что ещё оставить или "
                               "поменять"}),
                "enhance_realism": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "естественнее кожа и встраивание в сцену"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "recast"
    CATEGORY = "fal/MiniMax"

    def recast(self, video, reference_1, resolution="1080P", reference_2=None,
               reference_3=None, reference_4=None, reference_urls="", prompt="",
               enhance_realism=False, seed=-1, enable_safety_checker=True):
        _require_deps()
        endpoint = "minimax/h3-max/recast"
        refs = []
        for img in (reference_1, reference_2, reference_3, reference_4):
            if img is not None:
                refs += _upload_image_input(img, 4 - len(refs))
        refs += _resolve_media_list(reference_urls, 4 - len(refs))

        url, dur, w, h, _ = _upload_video_input_ex(
            video, label="видео для recast", min_duration=None)
        if dur is not None and not 4.95 <= dur <= 30.05:
            raise RuntimeError(f"Видео {dur:.2f} с, а Recast принимает 5–30 с "
                               f"(и планы не длиннее 15 с)")
        args = {
            "video_url": url,
            "reference_image_urls": refs,
            "resolution": resolution,
            "enhance_realism": bool(enhance_realism),
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if prompt.strip():
            args["prompt"] = prompt.strip()
        _seed_arg(args, seed)

        est = dur or 10.0
        print(f"[fal {endpoint}] людей на замену: {len(refs)}, {resolution}, "
              f"{est:.1f} с, ориентировочная стоимость "
              f"~${_RECAST_RATE[resolution] * est:.2f}")
        result = _run_request(endpoint, args, est_seconds=max(120, int(est * 20) + 120))
        if (result or {}).get("seed") is not None:
            print(f"[fal {endpoint}] seed: {result['seed']}")
        return _h3max_finish(result, "minimax_h3max_recast", endpoint)


_EXTEND_RATE = {
    "max": {"480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.32},
    "turbo": {"480P": 0.025, "768P": 0.04, "1080P": 0.08, "2K": 0.16},
}


def _h3max_audio_refs(audios, audio_refs):
    urls = [_upload_audio_input(a) for a in audios if a is not None][:3]
    return urls + _resolve_media_list(audio_refs, 3 - len(urls))


class MinimaxH3MaxExtend:
    """MiniMax H3 Max Extend — продолжает видео по промпту: 0.71–15 с нового
    материала. Промпт описывает продолжение, а не исходник.
    output: extended — исходник и продолжение одним роликом; continuation —
    только новое, начиная с 1.625-с повтора конца исходника.
    Исходник 1.625–60 с, до 50 МБ, пропорции от 0.4 до 2.5.
    Аудио-референсы (до 3, 2–15 с, суммарно до 15 с) задают звук продолжения.
    Цена за секунду нового материала: Max $0.05/0.08/0.16/0.32, Turbo
    вдвое дешевле (480P/768P/1080P/2K); у Max сверх 4096 токенов
    референсов — $0.02 за 1000."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "что происходит дальше"}),
                "model": (_H3MAX_MODELS, {"default": _H3MAX_MODELS[0]}),
                "duration": ("FLOAT", {"default": 5.0, "min": 0.71, "max": 15.0,
                                       "step": 0.01,
                                       "tooltip": "секунды нового материала"}),
                "resolution": (["768P", "480P", "1080P", "2K"], {"default": "768P"}),
                "aspect_ratio": (["auto", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"], {
                    "default": "auto",
                    "tooltip": "auto — как у исходника; иначе видео кадрируется"}),
                "output": (["extended", "continuation"], {
                    "default": "extended",
                    "tooltip": "extended — исходник + продолжение; continuation — "
                               "только новое (с 1.625 с конца исходника)"}),
            },
            "optional": {
                "audio_1": ("AUDIO",),
                "audio_2": ("AUDIO",),
                "audio_3": ("AUDIO",),
                "audio_refs": ("STRING", {"multiline": True, "default": ""}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": True}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "extend"
    CATEGORY = "fal/MiniMax"

    def extend(self, video, prompt, model=_H3MAX_MODELS[0], duration=5.0,
               resolution="768P", aspect_ratio="auto", output="extended",
               audio_1=None, audio_2=None, audio_3=None, audio_refs="",
               enable_prompt_expansion=True, seed=-1, enable_safety_checker=True):
        _require_deps()
        if not prompt.strip():
            raise RuntimeError("Нужен prompt: что происходит дальше")
        tier = _h3max_tier(model)
        endpoint = ("minimax/h3-max-turbo" if tier == "turbo" else "minimax/h3-max") \
            + "/extend-video"
        url, dur, _, _, _ = _upload_video_input_ex(
            video, label="видео для продолжения", min_duration=None)
        if dur is not None and not 1.6 <= dur <= 60.05:
            raise RuntimeError(f"Видео {dur:.2f} с, а Extend принимает 1.625–60 с")
        args = {
            "video_url": url,
            "prompt": prompt,
            "duration": round(float(duration), 3),
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "output": output,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "enable_safety_checker": bool(enable_safety_checker),
        }
        auds = _h3max_audio_refs((audio_1, audio_2, audio_3), audio_refs)
        if auds:
            args["reference_audio_urls"] = auds
        _seed_arg(args, seed)

        cost = _EXTEND_RATE[tier].get(resolution, 0.08) * duration
        print(f"[fal {endpoint}] +{duration:g} с, {resolution}, {output}"
              + (f", аудио-референсов {len(auds)}" if auds else "")
              + f", ориентировочная стоимость ~${cost:.2f}"
              + (" + референсы сверх 4096 токенов" if tier == "max" else ""))
        result = _run_request(endpoint, args, est_seconds=max(30, int(duration * 4) + 30))
        return _h3max_finish(result, "minimax_h3max_extend", endpoint)


_INSERT_RATE = {"480p": 0.05, "768p": 0.06}


class MinimaxH3MaxInsert:
    """MiniMax H3 Max Insert — вставляет новую сцену в готовое видео.
    Результат: исходник до start_time, новая сцена длиной duration, затем
    исходник с resume_time. Сцену задают промпт и референсы (до 9 картинок,
    до 3 видео). color_match подгоняет цвет сцены под исходник.
    Цена за секунду новой сцены: $0.05 (480p), $0.06 (768p); сверх 4096
    токенов референсов — $0.02 за 1000."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "prompt": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "что происходит во вставке"}),
                "start_time": ("FLOAT", {"default": 5.0, "min": 1.625, "max": 60.0,
                                         "step": 0.001,
                                         "tooltip": "секунда исходника, где "
                                                    "начинается вставка"}),
                "resume_time": ("FLOAT", {"default": 5.0, "min": 0.0, "max": 60.0,
                                          "step": 0.001,
                                          "tooltip": "секунда исходника, с которой "
                                                     "он продолжается после вставки"}),
                "duration": ("FLOAT", {"default": 5.0, "min": 5.0, "max": 13.0,
                                       "step": 0.01,
                                       "tooltip": "длина новой сцены, с"}),
                "resolution": (["768p", "480p"], {"default": "768p"}),
            },
            "optional": {
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "image_urls": ("STRING", {"multiline": True, "default": ""}),
                "ref_video": ("VIDEO",),
                "video_refs": ("STRING", {"multiline": True, "default": ""}),
                "color_match": ("BOOLEAN", {"default": True}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": True}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "insert"
    CATEGORY = "fal/MiniMax"

    def insert(self, video, prompt, start_time, resume_time, duration=5.0,
               resolution="768p", image_1=None, image_2=None, image_3=None,
               image_4=None, image_urls="", ref_video=None, video_refs="",
               color_match=True, enable_prompt_expansion=True, seed=-1):
        _require_deps()
        endpoint = "minimax/h3-max/insert-video"
        if resume_time < start_time:
            raise RuntimeError(f"resume_time {resume_time:g} с раньше start_time "
                               f"{start_time:g} с")
        url, dur, _, _, _ = _upload_video_input_ex(
            video, label="видео для вставки", min_duration=None)
        if dur is not None and resume_time > dur + 0.05:
            raise RuntimeError(f"resume_time {resume_time:g} с дальше конца "
                               f"исходника ({dur:.2f} с)")
        imgs = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                imgs += _upload_image_input(img, 9 - len(imgs))
        imgs += _resolve_media_list(image_urls, 9 - len(imgs))
        vids = [_upload_video_input(ref_video, label="ref_video")[0]] if ref_video is not None else []
        vids += _resolve_media_list(video_refs, 3 - len(vids))

        args = {
            "video_url": url,
            "start_time": round(float(start_time), 3),
            "resume_time": round(float(resume_time), 3),
            "duration": round(float(duration), 3),
            "resolution": resolution,
            "color_match": bool(color_match),
            "enable_prompt_expansion": bool(enable_prompt_expansion),
        }
        if prompt.strip():
            args["prompt"] = prompt.strip()
        if imgs:
            args["reference_image_urls"] = imgs
        if vids:
            args["reference_video_urls"] = vids
        _seed_arg(args, seed)
        if not prompt.strip() and not imgs and not vids:
            raise RuntimeError("Опиши вставку в prompt или подключи референсы")

        cut = resume_time - start_time
        print(f"[fal {endpoint}] вставка {duration:g} с на {start_time:g} с"
              + (f", вырезается {cut:g} с исходника" if cut else "")
              + f", {resolution}, референсов {len(imgs)}+{len(vids)}, "
              f"ориентировочная стоимость ~${_INSERT_RATE[resolution] * duration:.2f}")
        result = _run_request(endpoint, args, est_seconds=max(60, int(duration * 10) + 60))
        res = result or {}
        if res.get("start_time") is not None:
            print(f"[fal {endpoint}] вставка: {res.get('start_time')}–"
                  f"{res.get('resume_time')} с, сгенерировано "
                  f"{res.get('injected_duration')} с, итог {res.get('duration')} с")
        return _h3max_finish(result, "minimax_h3max_insert", endpoint)


_3D_RATE = {"480P": 0.05, "768P": 0.08, "1080P": 0.16}


class MinimaxH3Max3DToVideo:
    """MiniMax H3 Max 3D-to-Video — превращает рендер из Blender / превиз в
    реалистичное видео: раскладка, камера и тайминг берутся из ролика,
    внешний вид — из референсов (до 8 картинок: окружение, персонажи,
    детали). Без референсов fal сам сгенерирует до
    max_generated_reference_images картинок (~$0.02–0.04 каждая).
    Исходник до 15 с и до 32 планов, длительность результата — как у него.
    Цена: $0.05/0.08/0.16 за секунду (480P/768P/1080P), минимум 5 с, плюс
    токены референсов."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO", {"tooltip": "рендер / превиз до 15 с"}),
                "resolution": (["768P", "480P", "1080P"], {"default": "768P"}),
            },
            "optional": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "что изображают прокси: «движущийся блок — "
                               "бегущий человек». Камера и тайминг — из видео"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "image_urls": ("STRING", {"multiline": True, "default": ""}),
                "max_generated_reference_images": ("INT", {
                    "default": 2, "min": 1, "max": 8,
                    "tooltip": "сколько референсов сгенерировать, если своих нет"}),
                "enable_safety_checker": ("BOOLEAN", {"default": True}),
            },
        }

    RETURN_TYPES = _H3MAX_RETURN_TYPES
    RETURN_NAMES = _H3MAX_RETURN_NAMES
    FUNCTION = "render"
    CATEGORY = "fal/MiniMax"

    def render(self, video, resolution="768P", prompt="", image_1=None,
               image_2=None, image_3=None, image_4=None, image_urls="",
               max_generated_reference_images=2, enable_safety_checker=True):
        _require_deps()
        endpoint = "minimax/h3-max/3d-to-video"
        url, dur, w, h, _ = _upload_video_input_ex(
            video, label="рендер для 3D-to-Video", min_duration=None)
        if dur is not None and dur > 15.05:
            raise RuntimeError(f"Видео {dur:.2f} с, а 3D-to-Video принимает до 15 с")
        imgs = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                imgs += _upload_image_input(img, 8 - len(imgs))
        imgs += _resolve_media_list(image_urls, 8 - len(imgs))
        args = {
            "video_url": url,
            "resolution": resolution,
            "enable_safety_checker": bool(enable_safety_checker),
        }
        if prompt.strip():
            args["prompt"] = prompt.strip()
        if imgs:
            args["reference_image_urls"] = imgs
        else:
            args["max_generated_reference_images"] = int(max_generated_reference_images)

        est = max(5.0, dur or 5.0)
        extra = "" if imgs else (f" + до {max_generated_reference_images} "
                                 f"сгенерированных референсов (~$0.02–0.04 шт)")
        print(f"[fal {endpoint}] {resolution}, {est:.1f} с, референсов {len(imgs)}, "
              f"ориентировочная стоимость ~${_3D_RATE[resolution] * est:.2f}"
              f" + токены референсов{extra}")
        result = _run_request(endpoint, args, est_seconds=max(120, int(est * 20) + 120))
        return _h3max_finish(result, "minimax_h3max_3d", endpoint)


# ---------------------------------------------------------------------------
# Seedance 2.5 — до 30 секунд одним дублем, до 50 мультимодальных референсов
# ---------------------------------------------------------------------------

DURATIONS_25 = ["auto"] + [str(i) for i in range(4, 31)]   # auto, 4..30
ASPECTS_25 = ASPECTS_20                                    # auto + 6 пропорций
_SD25_RES = ["720p", "480p", "1080p", "4k"]
_SD25_BITRATE = ["standard", "high"]
_SD25_TIERS = ["standard", "flash"]
_SD25_TASKS = ["reference", "editing", "extension", "auto"]
_SD25_FORMATS = ["mp4", "mov"]

# лимиты референсов: (картинки, видео, аудио, всего файлов)
_SD25_LIMITS = {"standard": (30, 10, 10, 50), "flash": (10, 5, 5, 20)}
_SD25_CLIP_MIN, _SD25_CLIP_MAX = 1.8, 30.2   # длительность одного клипа, с
_SD25_EXTEND_MAX = 120.0     # extension с одним видео: до 120 с на входе

# лимиты fal на видео-референс: сторона кадра, отношение сторон, fps, вес файла
_SD25_SIDE_MIN, _SD25_SIDE_MAX = 300, 6000
_SD25_ASPECT_MIN, _SD25_ASPECT_MAX = 0.4, 2.5
_SD25_FPS_MIN, _SD25_FPS_MAX = 24.0, 60.0
_SD25_VIDEO_MAX_MB = 200


def _sd25_check_video(label, dur, w, h, fps, size_bytes):
    """Лимиты fal на видео-референс Seedance 2.5 — до загрузки файла. Что из
    метаданных прочитать не удалось, не проверяется. Частота 23.976 проходит
    как 24: отказываем только явно выходящим за 24–60 fps."""
    problems = []
    if w and h:
        if min(w, h) < _SD25_SIDE_MIN or max(w, h) > _SD25_SIDE_MAX:
            problems.append(f"кадр {w}x{h} — сторона должна быть от "
                            f"{_SD25_SIDE_MIN} до {_SD25_SIDE_MAX} px")
        ratio = w / h
        if ratio < _SD25_ASPECT_MIN - 1e-3 or ratio > _SD25_ASPECT_MAX + 1e-3:
            problems.append(f"отношение сторон {ratio:.2f} ({w}x{h}) — нужно от "
                            f"{_SD25_ASPECT_MIN:g} до {_SD25_ASPECT_MAX:g}")
    if fps and (fps < _SD25_FPS_MIN - 0.1 or fps > _SD25_FPS_MAX + 0.1):
        problems.append(f"{fps:g} fps — нужно от {_SD25_FPS_MIN:g} до "
                        f"{_SD25_FPS_MAX:g}")
    if size_bytes and size_bytes > _SD25_VIDEO_MAX_MB * 1024 * 1024:
        problems.append(f"файл {size_bytes / 1048576:.0f} МБ — нужно до "
                        f"{_SD25_VIDEO_MAX_MB} МБ")
    if problems:
        raise RuntimeError(
            f"Seedance 2.5 не примет {label}: " + "; ".join(problems) + ". "
            "Исправь ролик до подключения: уменьши или обрежь кадр, приведи "
            "частоту к 24–60 fps, пережми файл.")


def _sd25_check_video_paths(video_refs):
    """Те же лимиты для локальных файлов из поля video_refs (ссылки проверить
    нечем — их проверит fal)."""
    for line in _split_media_refs(video_refs):
        if line.lower().startswith(("http://", "https://", "data:")):
            continue
        if os.path.isfile(line):
            dur, w, h = _probe_video_info(line)
            _sd25_check_video(os.path.basename(line), dur, w, h,
                              _probe_video_fps(line), os.path.getsize(line))


# лимиты fal на референсы — в подсказках входов (подробно в README)
_SD25_IMG_TIP = ("до 30 картинок (flash: 10), до 30 МБ каждая; каждый кадр "
                 "батча — отдельная картинка, в промпте @Image1, @Image2 …")
_SD25_VID_TIP = ("до 10 видео (flash: 5): каждое 1.8–30.2 с и до 200 МБ, в сумме "
                 "до 30.2 с, сторона 300–6000 px, отношение сторон 0.4–2.5, "
                 "24–60 fps; в промпте @Video1 …")
_SD25_AUD_TIP = ("до 10 аудио (flash: 5): каждое 1.8–30.2 с и до 15 МБ, в сумме "
                 "до 30.2 с; в промпте @Audio1 …")

# новые виджеты 2.5 — только в конце optional, чтобы не сдвигать сохранённые
_SD25_TIER_INPUT = (_SD25_TIERS, {
    "default": "standard",
    "tooltip": "flash — быстрый уровень: ~$0.30/с в 720p вместо ~$0.47/с, "
               "только 480p и 720p, без черновика"})
_SD25_DRAFT_INPUT = ("BOOLEAN", {
    "default": False,
    "tooltip": "Черновик: дубль считается в 480p (resolution игнорируется) и "
               "возвращает draft_id. За 14 дней его можно досчитать в 1080p "
               "или 4K нодой Seedance 2.5 Draft Complete. Только standard"})
_SD25_FORMAT_INPUT = (_SD25_FORMATS, {
    "default": "mp4", "tooltip": "mov — для постпродакшена"})


def _sd25_endpoint(kind, tier, resolution, draft=False):
    """Эндпоинт Seedance 2.5 нужного уровня. Flash умеет только 480p и 720p
    и не делает черновиков — говорим об этом до загрузки файлов."""
    if tier != "flash":
        return f"bytedance/seedance-2.5/{kind}"
    if draft:
        raise RuntimeError(
            "Черновик (draft) есть только у уровня standard — выключи draft "
            "или переключи tier на standard.")
    if resolution in ("1080p", "4k"):
        raise RuntimeError(
            f"Seedance 2.5 Flash считает только 480p и 720p, а выбрано "
            f"{resolution}. Понизь разрешение или переключи tier на standard.")
    return f"bytedance/seedance-2.5/flash/{kind}"


def _sd25_output_args(args, draft, codec, output_format):
    if draft:
        args["draft"] = True
    if codec and codec != "auto":
        args["codec"] = codec
    if output_format and output_format != "mp4":
        args["output_format"] = output_format


def _sd25_collect_refs(images, videos, audios,
                       image_urls="", video_refs="", audio_refs="",
                       tier="standard", task="reference"):
    """Референсы Seedance 2.5: до 30 картинок, 10 видео, 10 аудио, всего <= 50
    (у Flash 10 / 5 / 5). Возвращает (картинки, видео, аудио, суммарная
    длительность видео)."""
    max_img, max_vid, max_aud, max_total = _SD25_LIMITS.get(tier, _SD25_LIMITS["standard"])
    # продолжение одного ролика: fal берёт до 120 с и шлёт в модель последние 30
    wired = sum(1 for v in videos if v is not None)
    clip_max = (_SD25_EXTEND_MAX if task == "extension" and wired == 1
                and not (video_refs or "").strip() else _SD25_CLIP_MAX)
    # видео первыми: их лимиты проверяются до любой загрузки
    _sd25_check_video_paths(video_refs)
    vid_urls, vid_total = [], 0.0
    for i, vid in enumerate(videos, 1):
        if vid is not None and len(vid_urls) < max_vid:
            url, d, _, _ = _upload_video_input(vid, label=f"video_{i}",
                                               min_duration=None,
                                               check=_sd25_check_video)
            if d:
                if d < _SD25_CLIP_MIN:
                    raise RuntimeError(
                        f"Референс-видео video_{i} длится {d:.2f} с — Seedance "
                        f"2.5 принимает клипы от {_SD25_CLIP_MIN} с. Похоже, во "
                        f"вход попал одиночный кадр или слишком короткий кусок.")
                if d > clip_max:
                    print(f"[fal] video_{i} длится {d:.1f} с — больше лимита "
                          f"{clip_max:g} с на клип, fal может отклонить")
                vid_total += min(d, _SD25_CLIP_MAX) if clip_max > _SD25_CLIP_MAX else d
            vid_urls.append(url)
    vid_urls += _resolve_media_list(video_refs, max_vid - len(vid_urls))
    if vid_total > _SD25_CLIP_MAX:
        print(f"[fal] суммарная длительность референс-видео {vid_total:.1f} с — "
              f"по документации пул видео рассчитан примерно на 30 с, "
              f"возможен отказ")

    img_urls = []
    for img in images:
        if img is not None and len(img_urls) < max_img:
            img_urls += _upload_image_input(img, max_img - len(img_urls))
    img_urls += _resolve_media_list(image_urls, max_img - len(img_urls))

    aud_urls = []
    for aud in audios:
        if aud is not None and len(aud_urls) < max_aud:
            aud_urls.append(_upload_audio_input(aud))
    aud_urls += _resolve_media_list(audio_refs, max_aud - len(aud_urls))

    if task in ("editing", "extension") and not vid_urls:
        raise RuntimeError(
            f"task = {task} работает с видео: подключи ролик во вход video_1 "
            f"или укажи его в video_refs.")
    if not img_urls and not vid_urls and not aud_urls:
        raise RuntimeError(
            "Не задано ни одного референса — подключи картинку, видео или "
            "аудио, либо укажи ссылки в image_urls / video_refs / audio_refs.")
    total = len(img_urls) + len(vid_urls) + len(aud_urls)
    if total > max_total:
        raise RuntimeError(
            f"Всего референсов {total}, а Seedance 2.5 ({tier}) принимает "
            f"максимум {max_total} файлов (до {max_img} картинок, "
            f"{max_vid} видео и {max_aud} аудио).")
    return img_urls, vid_urls, aud_urls, vid_total


def _sd25_result(endpoint, result):
    """(url, seed, draft_id) из ответа Seedance 2.5."""
    url = ((result or {}).get("video") or {}).get("url")
    if not url:
        raise RuntimeError(f"fal не вернул видео: {result}")
    seed_out = (result or {}).get("seed")
    if seed_out is not None:
        print(f"[fal {endpoint}] seed результата: {seed_out}")
    draft_id = (result or {}).get("draft_id") or ""
    if draft_id:
        print(f"[fal {endpoint}] draft_id: {draft_id} — досчитать в 1080p или 4K "
              f"можно 14 дней нодой Seedance 2.5 Draft Complete")
    return url, int(seed_out) if seed_out is not None else -1, str(draft_id)


def _run25(endpoint, args, extra_seconds=0.0, has_video=False):
    """Запуск Seedance 2.5. Возвращает (url, seed, draft_id) — сид приходит в
    ответе, draft_id непустой только у черновика."""
    print(f"[fal {endpoint}] ориентировочная стоимость: "
          f"{_video_cost_text(endpoint, args, extra_seconds, has_video)}")
    est = _est_video_seconds(args.get("duration"), fast="/flash/" in endpoint,
                             ref="reference" in endpoint)
    return _sd25_result(endpoint, _run_request(endpoint, args, est))


_SD25_RETURN_TYPES = RETURN_TYPES + ("INT", "STRING")
_SD25_RETURN_NAMES = RETURN_NAMES + ("seed", "draft_id")


class Seedance25Video:
    """Seedance 2.5 — до 30 секунд одним непрерывным дублем (у 2.0 было 15),
    синхронный звук, семь пропорций.

    Без картинки — text-to-video, с подключённой image — image-to-video,
    end_image задаёт последний кадр. В режиме с картинкой пропорции берутся
    из неё: API принимает там только aspect_ratio = auto, поэтому виджет
    не отправляется.

    Сид на вход не принимается — модель выбирает его сама и возвращает в
    выходе seed. Цена по токенам (ширина x высота x секунды x 24 / 1024):
    примерно $0.22/с в 480p, $0.47/с в 720p, $1.16/с в 1080p и $1.84/с в 4K.
    Звук на цену не влияет.

    tier = flash — быстрый уровень, ~$0.30/с в 720p, только 480p и 720p.
    draft — черновик в 480p с выходом draft_id: тот же дубль потом
    досчитывается в 1080p или 4K нодой Seedance 2.5 Draft Complete."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (_SD25_RES, {"default": "720p"}),
                "duration": (DURATIONS_25, {
                    "default": "auto",
                    "tooltip": "auto или 4–30 с. Тридцать секунд в 720p "
                               "стоят около $14 — смотри оценку в заголовке"}),
                "aspect_ratio": (ASPECTS_25, {
                    "default": "16:9",
                    "tooltip": "игнорируется, если подключена image — "
                               "пропорции берутся из картинки"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
                "bitrate_mode": (_SD25_BITRATE, {
                    "default": "standard",
                    "tooltip": "high — выше битрейт выходного файла, "
                               "на стоимость не влияет"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр -> image-to-video"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр (нужна image)"}),
                "duration_override": DURATION_OVERRIDE_INPUT,
                "tier": _SD25_TIER_INPUT,
                "draft": _SD25_DRAFT_INPUT,
                "codec": _SD_CODEC_INPUT,
                "output_format": _SD25_FORMAT_INPUT,
            },
        }

    RETURN_TYPES = _SD25_RETURN_TYPES
    RETURN_NAMES = _SD25_RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution="720p", duration="auto",
                 aspect_ratio="16:9", generate_audio=True,
                 bitrate_mode="standard", image=None, end_image=None,
                 duration_override=0.0, tier="standard", draft=False,
                 codec="auto", output_format="mp4"):
        _require_deps()
        if image is None and end_image is not None:
            raise RuntimeError(
                "end_image задаёт последний кадр и работает только вместе "
                "с image — подключи стартовый кадр во вход image.")
        endpoint = _sd25_endpoint(
            "image-to-video" if image is not None else "text-to-video",
            tier, resolution, draft)
        args = {
            "prompt": prompt,
            "resolution": resolution,
            "duration": _duration_value(duration, duration_override, 4, 30),
            "generate_audio": bool(generate_audio),
            "bitrate_mode": bitrate_mode,
        }
        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
        else:
            args["aspect_ratio"] = aspect_ratio
        _sd25_output_args(args, draft, codec, output_format)
        url, seed_out, draft_id = _run25(endpoint, args)
        return _finish(url, "seedance25") + (seed_out, draft_id)


class Seedance25Reference:
    """Seedance 2.5 Reference-to-Video — до 30 картинок, 10 видео и 10 аудио,
    всего не больше 50 файлов (у 2.0 было 9/3/3 и потолок 12).

    В промпте на референсы ссылаются как @Image1, @Video1, @Audio1 —
    нумерация идёт по порядку: сначала входы image_1..image_4, затем строки
    image_urls. Клипы видео и аудио — от 1.8 до 30.2 секунд каждый.

    Тарификация отличается от обычной: в токены входит и длительность
    входного видео, а если подан хотя бы один видео-референс, весь запрос
    считается по сниженному тарифу (примерно x0.6).

    task: reference — медиа как ориентир; editing — правка ролика из
    video_1 (пропорции и длительность берутся из него); extension —
    продолжение ролика (одно видео до 120 с, в модель уходят последние 30);
    auto — модель решает сама по промпту и референсам.

    tier = flash — быстрый уровень: 10 картинок, 5 видео, 5 аудио, только
    480p и 720p. draft — черновик в 480p с выходом draft_id для досчёта в
    1080p или 4K нодой Seedance 2.5 Draft Complete."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "ссылки на референсы: @Image1, @Video1, @Audio1"}),
                "resolution": (_SD25_RES, {"default": "720p"}),
                "duration": (DURATIONS_25, {"default": "auto"}),
                "aspect_ratio": (ASPECTS_25, {"default": "auto"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
                "bitrate_mode": (_SD25_BITRATE, {"default": "standard"}),
            },
            "optional": {
                "image_1": ("IMAGE", {"tooltip": _SD25_IMG_TIP}),
                "image_2": ("IMAGE",), "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "video_1": ("VIDEO", {"tooltip": _SD25_VID_TIP}),
                "video_2": ("VIDEO",), "video_3": ("VIDEO",),
                "audio_1": ("AUDIO", {"tooltip": _SD25_AUD_TIP}),
                "audio_2": ("AUDIO",), "audio_3": ("AUDIO",),
                "image_urls": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "video_refs": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "audio_refs": ("STRING", {"default": "", "tooltip":
                                          "ссылки или пути, через запятую"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
                "duration_override": DURATION_OVERRIDE_INPUT,
                "tier": _SD25_TIER_INPUT,
                "task": (_SD25_TASKS, {
                    "default": "reference",
                    "tooltip": "reference — медиа как ориентир. editing — "
                               "правка видео: duration и aspect_ratio не "
                               "действуют, берутся из ролика (до 30 с). "
                               "extension — продолжение: одно видео до 120 с, "
                               "в модель идут последние 30 с, aspect_ratio из "
                               "ролика. auto — решает модель. Для editing и "
                               "extension нужно видео"}),
                "draft": _SD25_DRAFT_INPUT,
                "codec": _SD_CODEC_INPUT,
                "output_format": _SD25_FORMAT_INPUT,
            },
        }

    RETURN_TYPES = _SD25_RETURN_TYPES
    RETURN_NAMES = _SD25_RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution="720p", duration="auto",
                 aspect_ratio="auto", generate_audio=True,
                 bitrate_mode="standard",
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="",
                 seed=-1, duration_override=0.0, tier="standard",
                 task="reference", draft=False, codec="auto",
                 output_format="mp4"):
        _require_deps()
        endpoint = _sd25_endpoint("reference-to-video", tier, resolution, draft)
        img_urls, vid_urls, aud_urls, vid_total = _sd25_collect_refs(
            (image_1, image_2, image_3, image_4),
            (video_1, video_2, video_3), (audio_1, audio_2, audio_3),
            image_urls, video_refs, audio_refs, tier=tier, task=task)

        args = {
            "prompt": prompt,
            "resolution": resolution,
            "duration": _duration_value(duration, duration_override, 4, 30),
            "aspect_ratio": aspect_ratio,
            "generate_audio": bool(generate_audio),
            "bitrate_mode": bitrate_mode,
        }
        if img_urls:
            args["image_urls"] = img_urls
        if vid_urls:
            args["video_urls"] = vid_urls
        if aud_urls:
            args["audio_urls"] = aud_urls
        if task and task != "reference":
            args["task"] = task
        _sd25_output_args(args, draft, codec, output_format)
        _seed_arg(args, seed)

        print(f"[fal] референсы Seedance 2.5: {len(img_urls)} картинок / "
              f"{len(vid_urls)} видео / {len(aud_urls)} аудио"
              + (f", task = {task}" if task != "reference" else ""))
        url, seed_out, draft_id = _run25(endpoint, args, extra_seconds=vid_total,
                                         has_video=bool(vid_urls))
        return _finish(url, "seedance25_ref") + (seed_out, draft_id)


class Seedance25DraftComplete:
    """Досчёт черновика Seedance 2.5 в 1080p или 4K: тот же дубль, что в
    480p-черновике. draft_id — выход draft_id ноды Seedance 2.5 с включённым
    draft; действует 14 дней и только с того же аккаунта fal.

    Досчёт оплачивается сверх черновика по полной цене разрешения:
    примерно $1.16/с в 1080p и $1.84/с в 4K (с видео-референсом в черновике —
    около $0.70/с и $1.13/с)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "draft_id": ("STRING", {
                    "default": "",
                    "tooltip": "выход draft_id ноды Seedance 2.5 Video или "
                               "Reference с включённым draft"}),
                "resolution": (["1080p", "4k"], {"default": "1080p"}),
                "codec": _SD_CODEC_INPUT,
                "output_format": _SD25_FORMAT_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("INT",)
    RETURN_NAMES = RETURN_NAMES + ("seed",)
    FUNCTION = "complete"
    CATEGORY = CATEGORY

    def complete(self, draft_id, resolution="1080p", codec="auto",
                 output_format="mp4"):
        _require_deps()
        draft_id = (draft_id or "").strip()
        if not draft_id:
            raise RuntimeError(
                "Пустой draft_id. Подключи выход draft_id ноды Seedance 2.5, "
                "запущенной с draft = true (уровень standard).")
        endpoint = "bytedance/seedance-2.5/draft/complete"
        args = {"draft_id": draft_id, "resolution": resolution}
        _sd25_output_args(args, False, codec, output_format)
        w, h = _px_dims(resolution, "16:9")
        per_sec = w * h * 24 / 1024 * _seedance_rate(endpoint, resolution)
        print(f"[fal {endpoint}] досчёт в {resolution}: ~${per_sec:.2f} за секунду "
              f"ролика (16:9), сверх стоимости черновика")
        url, seed_out, _ = _sd25_result(endpoint, _run_request(endpoint, args, 300))
        return _finish(url, "seedance25_final") + (seed_out,)


# ---------------------------------------------------------------------------
# GPT Image 2.5 — Flare (быстрый, дефолтный) и Sunburst (точный, для финала)
# ---------------------------------------------------------------------------

# $ за изображение: пиксели -> тариф по уровню качества. Таблицы Flare и
# Sunburst у fal совпадают, различаются модели скоростью и точностью правок.
_GPT25_PRICES = [
    (1024 * 768, {"low": 0.00402, "medium": 0.00903, "high": 0.03612,
                  "xhigh": 0.06420, "max": 0.14445}),
    (1024 * 1024, {"low": 0.00588, "medium": 0.01317, "high": 0.05268,
                   "xhigh": 0.09366, "max": 0.21072}),
    (1024 * 1536, {"low": 0.00474, "medium": 0.01029, "high": 0.04116,
                   "xhigh": 0.07377, "max": 0.16464}),
    (1920 * 1080, {"low": 0.00441, "medium": 0.01029, "high": 0.03960,
                   "xhigh": 0.07041, "max": 0.15840}),
    (2560 * 1440, {"low": 0.00615, "medium": 0.01434, "high": 0.05529,
                   "xhigh": 0.09828, "max": 0.22110}),
    (3840 * 2160, {"low": 0.01113, "medium": 0.02595, "high": 0.10008,
                   "xhigh": 0.17790, "max": 0.40026}),
]

# Первые значения — идентификаторы (стабильный контракт для API/скриптов);
# человекочитаемые подписи оставлены в конце для старых воркфлоу.
_GPT25_MODELS = ["flare", "sunburst",
                 "flare (быстрее, для потока)", "sunburst (точнее, для финала)"]
_GPT25_QUALITY = ["high", "auto", "low", "medium", "xhigh", "max"]
_GPT25_BACKGROUND = ["auto", "transparent", "opaque"]
_GPT25_FORMATS = ["png", "webp", "jpeg"]
_GPT25_MAX_IMAGES = 16      # столько референсов принимает edit-эндпоинт
_GPT25_MAX_EDGE = 3840      # и не больше 3840 px по стороне, кратно 16


def _gpt25_tier(model):
    return "sunburst" if model.startswith("sunburst") else "flare"


def _gpt25_cost_text(args):
    size = args.get("image_size", "auto")
    if isinstance(size, dict):
        px = size.get("width", 1024) * size.get("height", 1024)
    else:
        px = _GPT_PRESET_PX.get(size, 1024 * 1024)
    prices = min(_GPT25_PRICES, key=lambda row: abs(row[0] - px))[1]
    quality = args.get("quality", "high")
    if quality == "auto":
        quality = "high"
    n = args.get("num_images", 1)
    return (f"~${prices.get(quality, prices['high']) * n:.3f} "
            f"({n} шт, {quality})")


def _gpt25_image_size(image_size, custom_width, custom_height):
    """Свой размер: кратно 16, не больше 3840 по стороне — иначе fal откажет."""
    if custom_width <= 0 or custom_height <= 0:
        return image_size
    w, h = int(custom_width), int(custom_height)
    fixed_w, fixed_h = (max(16, min(_GPT25_MAX_EDGE, (v // 16) * 16)) for v in (w, h))
    if (fixed_w, fixed_h) != (w, h):
        print(f"[fal gpt-image-2.5] размер {w}x{h} поправлен на "
              f"{fixed_w}x{fixed_h}: сторона должна быть кратна 16 и не "
              f"больше {_GPT25_MAX_EDGE} px")
    return {"width": fixed_w, "height": fixed_h}


def _download_images_rgba(urls):
    """Как _download_images_as_tensor, но сохраняет альфу: возвращает
    (IMAGE (B,H,W,3), MASK (B,H,W)). Маска — по конвенции ComfyUI, где
    1 = прозрачно (как отдаёт Load Image)."""
    import torch
    pils = []
    for u in urls:
        try:
            data = _download_bytes(u)
        except Exception as e:
            raise RuntimeError(
                "Результат сгенерирован, но не скачался с CDN fal "
                f"({type(e).__name__}). Файлы доступны по ссылкам (выход "
                f"image_urls / открой в браузере):\n  " + "\n  ".join(urls)
            ) from e
        pils.append(Image.open(io.BytesIO(data)))
    base = pils[0].size
    rgbs, alphas = [], []
    for p in pils:
        if p.size != base:
            p = p.resize(base, Image.LANCZOS)
        rgba = p.convert("RGBA")
        arr = np.asarray(rgba).astype(np.float32) / 255.0
        rgbs.append(arr[..., :3])
        alphas.append(1.0 - arr[..., 3])   # 1 = прозрачная область
    return (torch.from_numpy(np.stack(rgbs)),
            torch.from_numpy(np.stack(alphas)))


def _run_gpt_image25(endpoint, args):
    print(f"[fal {endpoint}] ориентировочная стоимость: {_gpt25_cost_text(args)}")
    result = _run_request(endpoint, args, est_seconds=45 * args.get("num_images", 1))
    urls = [img["url"] for img in (result or {}).get("images", []) if img.get("url")]
    if not urls:
        raise RuntimeError(f"fal не вернул изображения: {result}")
    images, alpha = _download_images_rgba(urls)
    return images, alpha, "\n".join(urls)


class GPTImage25:
    """GPT Image 2.5 — два варианта одной модели. **flare** быстрее (примерно
    вдвое меньше задержка, чем у GPT Image 2) и подходит для потока и
    прототипов; **sunburst** точнее держит контекст при правках и не трогает
    те части кадра, которых не касается промпт — под финальную графику.
    Тарифы у обоих одинаковые.

    Без подключённых картинок работает как text-to-image, с картинками
    (до 16 штук: сокеты image_1..image_4 плюс ссылки в extra_image_urls) —
    как edit. Маска указывает область для изменения: белое = менять.

    Новое по сравнению с GPT Image 2: уровни качества xhigh и max, прозрачный
    фон (background = transparent) и выбор формата выхода. Альфа-канал
    приходит отдельным выходом alpha (1 = прозрачно), как у Load Image."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "model": (_GPT25_MODELS, {"default": _GPT25_MODELS[0], "tooltip":
                                            "flare — быстрее, для потока; sunburst — точнее, для финала"}),
                "image_size": (GPT_IMAGE_SIZES, {"default": "landscape_4_3"}),
                "quality": (_GPT25_QUALITY, {
                    "default": "high",
                    "tooltip": "xhigh и max заметно дороже: на 1024x1024 это "
                               "$0.094 и $0.211 против $0.053 у high"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "mask": ("MASK", {"tooltip": "белое = область, которую менять"}),
                "custom_width": ("INT", {"default": 0, "min": 0,
                                         "max": _GPT25_MAX_EDGE, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0,
                                          "max": _GPT25_MAX_EDGE, "step": 16}),
                "extra_image_urls": ("STRING", {"default": "", "tooltip":
                                                "ссылки или пути, через запятую"}),
                "background": (_GPT25_BACKGROUND, {
                    "default": "auto",
                    "tooltip": "transparent — прозрачный фон; работает только "
                               "с png и webp"}),
                "output_format": (_GPT25_FORMATS, {"default": "png"}),
                "output_compression": ("INT", {
                    "default": 0, "min": 0, "max": 100,
                    "tooltip": "0 — не задавать. Только для jpeg и webp"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/GPT Image"

    def generate(self, prompt, model=_GPT25_MODELS[0],
                 image_size="landscape_4_3", quality="high", num_images=1,
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 mask=None, custom_width=0, custom_height=0,
                 extra_image_urls="", background="auto",
                 output_format="png", output_compression=0):
        _require_deps()
        urls = (_upload_image_input(images_batch, _GPT25_MAX_IMAGES)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, _GPT25_MAX_IMAGES - len(urls))
        urls += _resolve_media_list(extra_image_urls, _GPT25_MAX_IMAGES - len(urls))

        if background == "transparent" and output_format == "jpeg":
            print("[fal gpt-image-2.5] jpeg не умеет прозрачность — "
                  "переключаю формат выхода на png")
            output_format = "png"

        args = {
            "prompt": prompt,
            "image_size": _gpt25_image_size(image_size, custom_width, custom_height),
            "quality": quality,
            "num_images": num_images,
            "output_format": output_format,
        }
        if background != "auto":
            args["background"] = background
        if output_compression > 0 and output_format in ("jpeg", "webp"):
            args["output_compression"] = int(output_compression)

        tier = _gpt25_tier(model)
        if urls:  # есть референсы -> edit-эндпоинт
            args["image_urls"] = urls
            if mask is not None:
                args["mask_url"] = _mask_to_url(mask)
            endpoint = f"openai/gpt-image-2.5/{tier}/edit"
        else:
            if mask is not None:
                raise RuntimeError(
                    "Маска подключена, но нет ни одной картинки: для инпейнта "
                    "подключи изображение в image_1.")
            endpoint = f"openai/gpt-image-2.5/{tier}/text-to-image"
        return _run_gpt_image25(endpoint, args)


# ---------------------------------------------------------------------------
# GPT Image 2.6 — Flare и Sunburst: reasoning, разметка, GIF и SVG
# ---------------------------------------------------------------------------

_GPT26_FORMATS = ["png", "webp", "jpeg", "gif", "svg"]
_GPT26_REASONING = ["high", "medium", "low"]
_GPT26_SVG_MODELS = ["gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
                     "gpt-5.6-terra", "gpt-5.5", "gpt-5.4"]


def _gpt26_cost_text(args):
    """Токенные тарифы 2.6 совпадают с 2.5 (текст $5/$10 за 1M, картинки $8/$30);
    таблица цен по размерам — та же, что у _GPT25_PRICES, снята при reasoning low.
    Более высокий reasoning тратит больше токенов и стоит дороже."""
    size = args.get("image_size", "auto")
    if isinstance(size, dict):
        px = size.get("width", 1024) * size.get("height", 1024)
    else:
        px = _GPT_PRESET_PX.get(size, 1024 * 1024)
    prices = min(_GPT25_PRICES, key=lambda row: abs(row[0] - px))[1]
    quality = args.get("quality", "high")
    if quality == "auto":
        quality = "high"
    per = prices.get(quality, prices["high"])
    n = args.get("num_images", 1)
    if args.get("output_format") == "gif":
        frames = args.get("frame_count", 9)
        return (f"~${per * n * frames:.3f} (gif: {frames} кадров × {n}, "
                f"оценка грубая — кадры делят пиксельный бюджет)")
    effort = args.get("reasoning_effort", "high")
    tail = "" if effort == "low" else f", reasoning {effort} — дороже"
    return f"~${per * n:.3f} ({n} шт, {quality}{tail})"


def _gpt26_markup_url(markup, markup_alpha, first_image):
    """Разметка для правки: IMAGE с рисунками (круги, стрелки, пометки) +
    MASK-альфа (1 = прозрачно, конвенция ComfyUI). Собирает RGBA PNG:
    прозрачный фон, видны только пометки. Размер должен совпадать с первой
    картинкой — fal сверяет."""
    pils = _tensor_batch_to_pil(markup)
    if not pils:
        raise RuntimeError("markup: пустой IMAGE-вход.")
    img = pils[0].convert("RGB")
    if markup_alpha is not None:
        arr = markup_alpha.cpu().numpy() if hasattr(markup_alpha, "cpu") \
            else np.asarray(markup_alpha)
        if arr.ndim == 3:
            arr = arr[0]
        alpha = ((1.0 - np.clip(arr, 0, 1)) * 255).astype(np.uint8)
        a_img = Image.fromarray(alpha, mode="L")
        if a_img.size != img.size:
            a_img = a_img.resize(img.size, Image.LANCZOS)
        img.putalpha(a_img)
    else:
        print("[fal gpt-image-2.6] markup без markup_alpha: фон останется "
              "непрозрачным — подключи маску, где 1 = прозрачная область")
        img = img.convert("RGBA")
    if first_image is not None:
        try:
            fh, fw = int(first_image.shape[1]), int(first_image.shape[2])
            if img.size != (fw, fh):
                raise RuntimeError(
                    f"markup {img.size[0]}x{img.size[1]} не совпадает с первой "
                    f"картинкой {fw}x{fh} — fal требует одинаковый размер.")
        except AttributeError:
            pass
    return _upload_pil(img)


def _download_gpt26_results(urls, output_format):
    """Результаты GPT Image 2.6 -> (IMAGE, MASK-альфа). GIF раскладывается на
    кадры батча; SVG растеризуется через cairosvg (если стоит), иначе ссылка
    попадает в текст ошибки, чтобы забрать файл вручную."""
    import torch
    if output_format == "svg":
        try:
            import cairosvg
        except ImportError:
            raise RuntimeError(
                "SVG сгенерирован, но для растеризации нужен cairosvg "
                "(pip install cairosvg). Файлы доступны по ссылкам:\n  "
                + "\n  ".join(urls))
        pils = []
        for u in urls:
            png = cairosvg.svg2png(bytestring=_download_bytes(u))
            pils.append(Image.open(io.BytesIO(png)).convert("RGBA"))
    elif output_format == "gif":
        pils = []
        for u in urls:
            im = Image.open(io.BytesIO(_download_bytes(u)))
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                pils.append(im.convert("RGBA"))
        print(f"[fal gpt-image-2.6] gif разложен на {len(pils)} кадров")
    else:
        return _download_images_rgba(urls)
    if not pils:
        raise RuntimeError(f"fal вернул пустой результат: {urls}")
    base = pils[0].size
    rgbs, alphas = [], []
    for p in pils:
        if p.size != base:
            p = p.resize(base, Image.LANCZOS)
        arr = np.asarray(p).astype(np.float32) / 255.0
        rgbs.append(arr[..., :3])
        alphas.append(1.0 - arr[..., 3])
    return (torch.from_numpy(np.stack(rgbs)),
            torch.from_numpy(np.stack(alphas)))


class GPTImage26:
    """GPT Image 2.6 — flare (быстрее, для потока) и sunburst (точнее держит
    контекст при правках, для финала). Тарифы одинаковые, как у 2.5.

    Без картинок — text-to-image, с картинками (до 16) — edit; маска задаёт
    область правки (белое = менять).

    Новое по сравнению с 2.5:
    • reasoning_effort — сколько модель планирует до рендера (low дешевле,
      high помогает плотному тексту и сложным раскладкам, но медленнее);
    • markup — правка по нарисованным пометкам: прозрачный PNG с кругами/
      стрелками поверх первой картинки (IMAGE markup + MASK markup_alpha,
      1 = прозрачно). Несовместимо с mask;
    • output_format = gif — анимация (frame_count кадров, frame_duration_ms);
      кадры приходят батчем IMAGE;
    • output_format = svg — вектор (только text-to-image, num_images = 1,
      svg_model выбирает конвертер; для растеризации нужен cairosvg)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "model": (_GPT25_MODELS, {"default": _GPT25_MODELS[0], "tooltip":
                                            "flare — быстрее, для потока; sunburst — точнее, для финала"}),
                "image_size": (GPT_IMAGE_SIZES, {"default": "landscape_4_3"}),
                "quality": (_GPT25_QUALITY, {"default": "high"}),
                "reasoning_effort": (_GPT26_REASONING, {
                    "default": "high",
                    "tooltip": "сколько модель планирует до рендера; "
                               "low дешевле и быстрее, high — для плотного "
                               "текста и сложных раскладок"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 10}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "mask": ("MASK", {"tooltip": "белое = область, которую менять"}),
                "markup": ("IMAGE", {"tooltip":
                                       "рисованные пометки (круги, стрелки) для правки первой картинки; несовместимо с mask"}),
                "markup_alpha": ("MASK", {"tooltip":
                                            "альфа разметки: 1 = прозрачно (как у Load Image)"}),
                "custom_width": ("INT", {"default": 0, "min": 0,
                                         "max": _GPT25_MAX_EDGE, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0,
                                          "max": _GPT25_MAX_EDGE, "step": 16}),
                "extra_image_urls": ("STRING", {"default": "", "tooltip":
                                                "ссылки или пути, через запятую"}),
                "background": (_GPT25_BACKGROUND, {
                    "default": "auto",
                    "tooltip": "transparent — прозрачный фон, только png и webp"}),
                "output_format": (_GPT26_FORMATS, {"default": "png"}),
                "output_compression": ("INT", {
                    "default": 0, "min": 0, "max": 100,
                    "tooltip": "0 — не задавать. Только для jpeg и webp"}),
                "frame_count": ("INT", {"default": 9, "min": 2, "max": 16,
                                        "tooltip": "только gif: число кадров"}),
                "frame_duration_ms": ("INT", {
                    "default": 200, "min": 20, "max": 2000, "step": 10,
                    "tooltip": "только gif: мс на кадр, округляется до 10"}),
                "svg_model": (_GPT26_SVG_MODELS, {
                    "default": "gpt-6-astra",
                    "tooltip": "только svg: модель-конвертер в вектор; "
                               "крупнее — точнее формы"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/GPT Image"

    def generate(self, prompt, model=_GPT25_MODELS[0],
                 image_size="landscape_4_3", quality="high",
                 reasoning_effort="high", num_images=1,
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 mask=None, markup=None, markup_alpha=None,
                 custom_width=0, custom_height=0, extra_image_urls="",
                 background="auto", output_format="png", output_compression=0,
                 frame_count=9, frame_duration_ms=200, svg_model="gpt-6-astra"):
        _require_deps()
        urls = (_upload_image_input(images_batch, _GPT25_MAX_IMAGES)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None:
                urls += _upload_image_input(img, _GPT25_MAX_IMAGES - len(urls))
        urls += _resolve_media_list(extra_image_urls, _GPT25_MAX_IMAGES - len(urls))

        if mask is not None and markup is not None:
            raise RuntimeError(
                "mask и markup несовместимы — оставь что-то одно: маска задаёт "
                "область правки, разметка — рисованные пометки.")
        if output_format == "svg":
            if urls:
                raise RuntimeError(
                    "SVG у GPT Image 2.6 — только text-to-image: отключи "
                    "картинки-референсы или выбери другой формат.")
            if num_images != 1:
                print("[fal gpt-image-2.6] svg: num_images должен быть 1 — исправляю")
                num_images = 1
        if background == "transparent" and output_format not in ("png", "webp"):
            print(f"[fal gpt-image-2.6] {output_format} не умеет прозрачность — "
                  "переключаю формат выхода на png")
            output_format = "png"

        args = {
            "prompt": prompt,
            "image_size": _gpt25_image_size(image_size, custom_width, custom_height),
            "quality": quality,
            "reasoning_effort": reasoning_effort,
            "num_images": num_images,
            "output_format": output_format,
        }
        if background != "auto":
            args["background"] = background
        if output_compression > 0 and output_format in ("jpeg", "webp"):
            args["output_compression"] = int(output_compression)
        if output_format == "gif":
            args["frame_count"] = int(frame_count)
            args["frame_duration_ms"] = int(frame_duration_ms)
        if output_format == "svg":
            args["svg_model"] = svg_model

        tier = _gpt25_tier(model)
        if urls:
            args["image_urls"] = urls
            if mask is not None:
                args["mask_url"] = _mask_to_url(mask)
            if markup is not None:
                args["markup_image_url"] = _gpt26_markup_url(
                    markup, markup_alpha, image_1)
            endpoint = f"openai/gpt-image-2.6/{tier}/edit"
        else:
            if mask is not None or markup is not None:
                raise RuntimeError(
                    "Маска/разметка подключена, но нет ни одной картинки: "
                    "подключи изображение в image_1.")
            endpoint = f"openai/gpt-image-2.6/{tier}/text-to-image"

        print(f"[fal {endpoint}] ориентировочная стоимость: {_gpt26_cost_text(args)}")
        est = 45 * num_images * (frame_count if output_format == "gif" else 1)
        result = _run_request(endpoint, args, est_seconds=est)
        img_urls = [i["url"] for i in (result or {}).get("images", [])
                    if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        images, alpha = _download_gpt26_results(img_urls, output_format)
        return images, alpha, "\n".join(img_urls)


# ---------------------------------------------------------------------------
# MAI-Image-2.7 (Microsoft) и MiniMax H3 Image — картинки с референсами
# ---------------------------------------------------------------------------

MAI_SIZES = ["square_hd", "portrait_4_3", "landscape_4_3", "portrait_3_2",
             "landscape_3_2", "portrait_16_9", "landscape_16_9"]
_MAI_PRESET_PX = dict(_PRESET_PX, portrait_3_2=832 * 1248, landscape_3_2=1248 * 832)


def _mai27_cost(tier, resolution, image_size, cw, ch, n_refs):
    """MAI 2.7 считается по токенам: ~px/1024 токенов на картинку.
    standard: $34/1M выход, flash: $10/1M; входные картинки ~$8/1M × 1024."""
    if cw > 0 and ch > 0:
        px = cw * ch
    else:
        px = _MAI_PRESET_PX.get(image_size, 1024 * 1024)
        if resolution == "2K":
            px *= 4
    out_rate = 10.0 if tier == "flash" else 34.0
    cost = px / 1024 * out_rate / 1e6
    if n_refs:
        cost += n_refs * 1024 * 8.0 / 1e6
    return cost


class MAIImage27:
    """MAI-Image-2.7 (Microsoft) через fal. Без картинок — text-to-image,
    с image_1..image_4 / extra_image_urls — edit (до 5 референсов).
    tier = flash — быстрый уровень примерно втрое дешевле.

    resolution: 1K (~1 МП) или 2K (стороны ×2); свой размер — от 768 px
    по стороне и не больше 4 194 304 px. Прозрачный фон (background =
    transparent) требует png или webp; альфа приходит выходом alpha."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "flash"], {"default": "standard"}),
                "resolution": (["1K", "2K"], {"default": "1K"}),
                "image_size": (MAI_SIZES, {"default": "square_hd"}),
                "background": (["opaque", "transparent"], {"default": "opaque"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "output_format": (["png", "webp", "jpeg"], {"default": "png"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/MAI"

    def generate(self, prompt, tier="standard", resolution="1K",
                 image_size="square_hd", background="opaque",
                 images_batch=None, image_1=None, image_2=None, image_3=None, image_4=None,
                 extra_image_urls="", custom_width=0, custom_height=0,
                 output_format="png"):
        _require_deps()
        custom = custom_width > 0 and custom_height > 0
        if custom:
            if custom_width < 768 or custom_height < 768:
                raise RuntimeError(
                    f"MAI-Image-2.7: сторона {min(custom_width, custom_height)} px — "
                    f"минимум 768 px.")
            if custom_width * custom_height > 4194304:
                raise RuntimeError(
                    "MAI-Image-2.7: сумма пикселей больше 4 194 304 (2048x2048).")
        urls = (_upload_image_input(images_batch, 5)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 5:
                urls += _upload_image_input(img, 5 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 5 - len(urls))

        if background == "transparent" and output_format == "jpeg":
            print("[fal mai-image-2.7] jpeg не умеет прозрачность — "
                  "переключаю формат выхода на png")
            output_format = "png"
        args = {
            "prompt": prompt,
            "resolution": resolution,
            "background": background,
            "output_format": output_format,
        }
        if custom:
            args["image_size"] = {"width": custom_width, "height": custom_height}
        elif urls or image_size != "square_hd":
            args["image_size"] = image_size
        # без картинок и с дефолтным пресетом размер пускай выберет модель
        if urls:
            args["image_urls"] = urls
            kind = "edit"
        else:
            kind = "text-to-image"
        endpoint = f"microsoft/mai-image-2.7/{'flash/' if tier == 'flash' else ''}{kind}"
        cost = _mai27_cost(tier, resolution, image_size, custom_width,
                           custom_height, len(urls))
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.4f} "
              f"({resolution}, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=30) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        images, alpha = _download_images_rgba(img_urls)
        return images, alpha, "\n".join(img_urls)


# $ за картинку по площади выхода: примеры MiniMax (1K / 2K / 4K).
# highspeed: выход вдвое дороже, входные картинки тоже ×2.
_H3IMG_PRICE = {"standard": [(1500000, 0.0218), (4500000, 0.0233),
                             (float("inf"), 0.0688)],
                "highspeed": [(1500000, 0.0353), (4500000, 0.0362),
                              (float("inf"), 0.136)]}
_H3IMG_REF_FEE = {"standard": 0.0043, "highspeed": 0.0086}


def _h3img_cost(tier, px, n_refs, num_images, n_loras):
    per = next(p for lim, p in _H3IMG_PRICE[tier] if px <= lim)
    cost = (per + _H3IMG_REF_FEE[tier] * n_refs) * num_images
    return cost


class MinimaxH3Image:
    """MiniMax H3 Image через fal. Без картинок — text-to-image, с
    image_1..image_4 / extra_image_urls — edit (до 16 референсов, стороны
    128–8192 px; в промпте ссылайся как Image 1, Image 2…).

    tier = highspeed — быстрый уровень (выход вдвое дороже, без LoRA).
    standard принимает до 4 LoRA (надбавка к цене). Размер: auto или
    пресет; свой — площадь 655 360–20 000 000 px, стороны 468–7745,
    отношение сторон от 1:3 до 3:1. После запуска нода печатает реальные
    токены и точную стоимость из usage."""

    @classmethod
    def INPUT_TYPES(cls):
        opt = {
            "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс; удобно для Load Image с очередью"}),
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
            "image_3": ("IMAGE",), "image_4": ("IMAGE",),
            "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
            "custom_width": ("INT", {"default": 0, "min": 0, "max": 7745, "step": 8}),
            "custom_height": ("INT", {"default": 0, "min": 0, "max": 7745, "step": 8}),
            "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
        }
        opt.update(_lora_slot_inputs(4))
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "highspeed"], {"default": "standard"}),
                "image_size": (["auto"] + IMG_SIZES, {"default": "auto"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 10}),
                "enable_prompt_expansion": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "LLM переписывает промпт в подробное описание; "
                               "при сбое expansion запрос падает, а не генерирует как есть"}),
            },
            "optional": opt,
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "actual_prompt")
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, prompt, tier="standard", image_size="auto", num_images=1,
                 enable_prompt_expansion=False, images_batch=None, image_1=None, image_2=None,
                 image_3=None, image_4=None, extra_image_urls="",
                 custom_width=0, custom_height=0, output_format="png", **kw):
        _require_deps()
        custom = custom_width > 0 and custom_height > 0
        if custom:
            px = custom_width * custom_height
            ar = custom_width / custom_height
            if not (655360 <= px <= 20000000):
                raise RuntimeError(
                    f"H3 Image: {custom_width}x{custom_height} ({px} px) — площадь "
                    f"должна быть от 655 360 до 20 000 000 px.")
            if not (468 <= custom_width <= 7745 and 468 <= custom_height <= 7745):
                raise RuntimeError("H3 Image: сторона кадра должна быть 468–7745 px.")
            if not (1 / 3 <= ar <= 3):
                raise RuntimeError("H3 Image: отношение сторон от 1:3 до 3:1.")
        else:
            px = 2048 * 2048 if image_size == "auto" \
                else _PRESET_PX.get(image_size, 1024 * 1024)

        urls = (_upload_image_input(images_batch, 16)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is None:
                continue
            h, w = int(img.shape[1]), int(img.shape[2])
            if not (128 <= w <= 8192 and 128 <= h <= 8192):
                raise RuntimeError(
                    f"H3 Image: референс {w}x{h} — сторона должна быть 128–8192 px.")
            urls += _upload_image_input(img, 16 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 16 - len(urls))

        loras = _build_loras(kw, 4)
        if loras and tier == "highspeed":
            raise RuntimeError(
                "H3 Image highspeed не принимает LoRA — выбери tier = standard "
                "или отключи LoRA-слоты.")

        args = {
            "prompt": prompt,
            "num_images": num_images,
            "enable_prompt_expansion": bool(enable_prompt_expansion),
            "output_format": output_format,
        }
        if custom:
            args["image_size"] = {"width": custom_width, "height": custom_height}
        elif image_size != "auto":
            args["image_size"] = image_size
        if loras:
            args["loras"] = loras
        if urls:
            args["image_urls"] = urls
            kind = "edit"
        else:
            kind = "text-to-image"
        endpoint = f"minimax/h3-image/{'highspeed/' if tier == 'highspeed' else ''}{kind}"
        cost = _h3img_cost(tier, px, len(urls), num_images, len(loras))
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.3f} "
              f"({num_images} шт, референсов: {len(urls)}"
              + (f", LoRA: {len(loras)} + надбавка" if loras else "") + ")")
        result = _run_request(endpoint, args, est_seconds=25 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        usage = result.get("usage") or {}
        if usage:
            tin = usage.get("input_tokens") or 0
            tout = usage.get("output_tokens") or 0
            det = usage.get("input_tokens_details") or {}
            img_in = det.get("image_tokens") or 0
            txt_in = max(0, tin - img_in)
            in_img_rate = 3.0 if tier == "highspeed" else 1.5
            out_rate = 7.6 if tier == "highspeed" else 3.8
            real = (txt_in * 2.3 + img_in * in_img_rate + tout * out_rate) / 1e6
            print(f"[fal {endpoint}] факт: вход {tin} токенов, выход {tout} "
                  f"≈ ${real:.4f}")
        return (_download_images_as_tensor(img_urls), "\n".join(img_urls),
                result.get("actual_prompt") or "")


# ---------------------------------------------------------------------------
# FLUX Video Upscale (Black Forest Labs) — апскейл видео на FLUX 3
# ---------------------------------------------------------------------------

_FVU_MODES = ["precise", "creative",
              "precise (точно по исходнику)", "creative (дорисовка деталей)"]

# $ за секунду выданного видео: режим -> тир разрешения
_FVU_RATE = {
    "precise": {"1080p": 0.14, "2K": 0.25, "4K": 0.55},
    "creative": {"1080p": 0.20, "2K": 0.35, "4K": 0.79},
}
_FVU_MAX_INPUT_SEC = 20.0   # документированный лимит входа


def _fvu_tier(w, h):
    """Тир тарификации по длинной стороне результата."""
    edge = max(int(w or 0), int(h or 0))
    if edge <= 1920:
        return "1080p"
    if edge <= 2560:
        return "2K"
    return "4K"


class FluxVideoUpscale:
    """FLUX Video Upscale от Black Forest Labs — супер-разрешение видео на
    FLUX 3. Это НЕ тот же апскейлер, что FLUX Vision Upscaler: тот работает
    с картинками, этот с роликами, и живёт в пространстве blackforestlabs/.

    Два режима. **precise** увеличивает строго по исходнику и ничего не
    придумывает — то, что нужно плейтам и монтажу. **creative** дорисовывает
    фактуру и мелкие детали, и только в нём имеет смысл `prompt`: им можно
    направить дорисовку. Здесь по умолчанию стоит precise (у самого fal
    дефолт creative) — он дешевле и не меняет материал.

    Цена считается за секунду ВЫДАННОГО видео по тиру разрешения:
    precise — $0.14 / $0.25 / $0.55 за секунду (1080p / 2K / 4K),
    creative — $0.20 / $0.35 / $0.79. Вход не длиннее 20 секунд."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "upscale_factor": ("FLOAT", {
                    "default": 2.0, "min": 1.0, "max": 4.0, "step": 0.1,
                    "tooltip": "пропорции исходника сохраняются"}),
                "mode": (_FVU_MODES, {"default": _FVU_MODES[0]}),
            },
            "optional": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "работает только в режиме creative — чем вести "
                               "дорисовку деталей"}),
                "safety_tolerance": ("INT", {
                    "default": 2, "min": 0, "max": 6,
                    "tooltip": "меньше — строже фильтр контента"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, video, upscale_factor=2.0, mode=_FVU_MODES[0],
                prompt="", safety_tolerance=2):
        _require_deps()
        url_in, dur, w, h = _upload_video_input(video, label="видео для апскейла",
                                                min_duration=None)
        if dur is not None and dur > _FVU_MAX_INPUT_SEC:
            raise RuntimeError(
                f"На входе {dur:.1f} с, а FLUX Video Upscale принимает не "
                f"больше {_FVU_MAX_INPUT_SEC:.0f} с (и 50 МБ). Нарежь ролик "
                f"на куски и склей после апскейла.")

        creative = mode.startswith("creative")
        args = {
            "video_url": url_in,
            "upscale_factor": float(upscale_factor),
            "creativity": 1 if creative else 0,
            "safety_tolerance": int(safety_tolerance),
        }
        if prompt.strip():
            if creative:
                args["prompt"] = prompt
            else:
                print("[fal flux-video-upscale] prompt игнорируется в режиме "
                      "precise — он влияет только на creative")

        endpoint = "blackforestlabs/flux-video-upscale"
        if w and h:
            ow, oh = int(w * upscale_factor), int(h * upscale_factor)
            tier = _fvu_tier(ow, oh)
            rate = _FVU_RATE["creative" if creative else "precise"][tier]
            cost = (f"~${rate * dur:.2f}" if dur else
                    f"${rate:.2f} за секунду результата")
            print(f"[fal {endpoint}] {w}x{h} -> {ow}x{oh} (тир {tier}), "
                  f"режим {'creative' if creative else 'precise'}"
                  + (f", {dur:.1f} с" if dur else "")
                  + f", ориентировочная стоимость {cost}")
        else:
            print(f"[fal {endpoint}] размер входа не прочитался — "
                  f"оценку стоимости не показываю")

        result = _run_request(endpoint, args, est_seconds=60 + (dur or 5) * 30)
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(out["url"], "flux_video_upscale")


# ---------------------------------------------------------------------------
# Topaz: новые раздельные эндпоинты (precision / generative / creative)
# и ByteDance Video Upscaler
# ---------------------------------------------------------------------------

# Все тарифы Topaz ниже — $ за секунду результата при 30 fps; на 60 fps цена
# удваивается. Тир определяется по высоте выходного кадра.
_TOPAZ_PRECISION_MODELS = [
    "Proteus", "Proteus Natural", "Iris", "Iris Low Quality",
    "Dione DV", "Dione TV", "Dione Robust", "Dione Dehalo", "Dione Robust Dehalo",
    "Artemis High Quality", "Artemis Medium Quality", "Artemis Low Quality",
    "Artemis Strong Halo", "Artemis Medium Halo", "Artemis Aliasing & Moire",
    "Gaia HQ", "Gaia CG", "Gaia 2", "Rhea",
    "Theia Fine Tune Detail", "Theia Fine Tune Fidelity",
]
_TOPAZ_GENERATIVE_MODELS = ["Starlight Precise 2.6", "Starlight HQ",
                            "Starlight Mini", "Starlight Sharp", "Starlight Fast 2"]

_TOPAZ_PRECISION_RATE = {"720p": 0.010, "1080p": 0.020, "4K": 0.060}
_TOPAZ_PRECISION_EXC = {                       # модели со своим прайсом
    "Proteus Natural": {"720p": 0.010, "1080p": 0.020, "4K": 0.050},
    "Gaia 2":          {"720p": 0.010, "1080p": 0.010, "4K": 0.030},
}
_TOPAZ_GENERATIVE_RATE = {"720p": 0.120, "1080p": 0.120, "4K": 0.260}
_TOPAZ_CREATIVE_RATE = {"720p": 0.300, "1080p": 0.300, "4K": 0.500}

_TOPAZ_FPS_INPUT = ("INT", {
    "default": 0, "min": 0, "max": 120,
    "tooltip": "0 — не интерполировать. Выше 30 fps тариф удваивается"})
_TOPAZ_FACTOR_INPUT = ("FLOAT", {"default": 2.0, "min": 1.0, "max": 8.0, "step": 0.25})
_TOPAZ_H264_INPUT = ("BOOLEAN", {
    "default": True,
    "tooltip": "H264 совместимее (превью в браузере); false = H265, меньше размер"})
_TOPAZ_MAX_INPUT_SEC = 300.0   # у всех трёх эндпоинтов вход ограничен 5 минутами


def _topaz_tier(height):
    if not height:
        return None
    if height <= 720:
        return "720p"
    if height <= 1080:
        return "1080p"
    return "4K"


def _topaz_cost2(rates, w, h, factor, dur, target_fps, model=None, exc=None):
    """Строка оценки для новых эндпоинтов Topaz."""
    if not (w and h and dur):
        return "оценка недоступна (не удалось прочитать метаданные видео)"
    out_h = int(h * factor)
    tier = _topaz_tier(out_h)
    table = (exc or {}).get(model) or rates
    per_sec = table[tier]
    if model == "Starlight Fast 2":
        per_sec /= 2.0                      # fal: Fast 2 стоит вдвое дешевле
    fps = target_fps if target_fps and target_fps > 0 else 30
    mult = max(1.0, fps / 30.0)             # «на 60 fps цена удваивается»
    total = per_sec * dur * mult
    note = f", {fps} fps" if mult != 1.0 else ""
    return (f"~${total:.2f} ({int(w * factor)}x{out_h}, тир {tier}, "
            f"{dur:.1f} с{note})")


def _topaz_prepare(video, upscale_factor):
    url, dur, w, h = _upload_video_input(video, label="видео для апскейла",
                                         min_duration=None)
    if dur is not None and dur > _TOPAZ_MAX_INPUT_SEC:
        raise RuntimeError(
            f"На входе {dur / 60:.1f} мин, а Topaz принимает ролики не длиннее "
            f"5 минут. Нарежь на куски и склей после апскейла.")
    return url, dur, w, h


def _topaz_run(endpoint, args, dur, prefix):
    result = _run_request(endpoint, args, est_seconds=60 + (dur or 10) * 15)
    out = (result or {}).get("video") or {}
    if not out.get("url"):
        raise RuntimeError(f"fal не вернул видео: {result}")
    return _finish(out["url"], prefix)


class TopazVideoPrecision:
    """Topaz Precision — честный апскейл без придумывания деталей: Proteus,
    Iris, Dione, Artemis, Gaia, Rhea, Theia (21 модель). То, что нужно плейтам
    и архивной съёмке, когда дорисовка недопустима.

    Тонкие настройки (-1 = дефолт выбранной модели): compression убирает
    артефакты сжатия, noise — шум, halo — ореолы по контрастным краям,
    recover_detail возвращает мелкую фактуру, grain добавляет зерно.
    Цена: $0.01 / $0.02 / $0.06 за секунду (720p / 1080p / 4K) при 30 fps."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "model": (_TOPAZ_PRECISION_MODELS, {"default": "Proteus"}),
                "upscale_factor": _TOPAZ_FACTOR_INPUT,
                "H264_output": _TOPAZ_H264_INPUT,
            },
            "optional": {
                "target_fps": _TOPAZ_FPS_INPUT,
                "compression": _TOPAZ_TUNE,
                "noise": _TOPAZ_TUNE,
                "halo": _TOPAZ_TUNE,
                "grain": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 0.1,
                                    "step": 0.01, "tooltip": "-1 = дефолт модели"}),
                "recover_detail": _TOPAZ_TUNE,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, video, model="Proteus", upscale_factor=2.0,
                H264_output=True, target_fps=0, compression=-1.0, noise=-1.0,
                halo=-1.0, grain=-1.0, recover_detail=-1.0):
        _require_deps()
        url, dur, w, h = _topaz_prepare(video, upscale_factor)
        endpoint = "topaz/upscale/video/precision"
        print(f"[fal {endpoint}] {model}, ориентировочная стоимость: "
              + _topaz_cost2(_TOPAZ_PRECISION_RATE, w, h, upscale_factor, dur,
                             target_fps, model, _TOPAZ_PRECISION_EXC))
        args = {"video_url": url, "model": model,
                "upscale_factor": float(upscale_factor),
                "H264_output": bool(H264_output)}
        if target_fps and target_fps > 0:
            args["target_fps"] = int(target_fps)
        for name, val in (("compression", compression), ("noise", noise),
                          ("halo", halo), ("grain", grain),
                          ("recover_detail", recover_detail)):
            if val is not None and val >= 0:
                args[name] = float(val)
        return _topaz_run(endpoint, args, dur, "topaz_precision")


class TopazVideoGenerative:
    """Topaz Generative — семейство Starlight: диффузионный проход, который
    восстанавливает правдоподобную фактуру там, где её в исходнике уже нет.
    Хорошо ложится на сгенерированное видео и на сильно пожатый материал.

    Starlight Fast 2 стоит вдвое дешевле остальных. Параметр softness
    (1 — резче, 5 — мягче) работает только у Starlight Precise 2.6.
    Цена: $0.12 за секунду до 1080p и $0.26 на 4K при 30 fps."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "model": (_TOPAZ_GENERATIVE_MODELS,
                          {"default": "Starlight Precise 2.6"}),
                "upscale_factor": _TOPAZ_FACTOR_INPUT,
                "H264_output": _TOPAZ_H264_INPUT,
            },
            "optional": {
                "target_fps": _TOPAZ_FPS_INPUT,
                "softness": ("INT", {
                    "default": 0, "min": 0, "max": 5,
                    "tooltip": "0 — дефолт Topaz. 1 резче, 5 мягче; "
                               "только для Starlight Precise 2.6"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, video, model="Starlight Precise 2.6", upscale_factor=2.0,
                H264_output=True, target_fps=0, softness=0):
        _require_deps()
        url, dur, w, h = _topaz_prepare(video, upscale_factor)
        endpoint = "topaz/upscale/video/generative"
        print(f"[fal {endpoint}] {model}, ориентировочная стоимость: "
              + _topaz_cost2(_TOPAZ_GENERATIVE_RATE, w, h, upscale_factor, dur,
                             target_fps, model))
        args = {"video_url": url, "model": model,
                "upscale_factor": float(upscale_factor),
                "H264_output": bool(H264_output)}
        if target_fps and target_fps > 0:
            args["target_fps"] = int(target_fps)
        if softness and softness > 0:
            if model != "Starlight Precise 2.6":
                print("[fal] softness поддерживает только Starlight Precise 2.6 "
                      "— параметр не отправляю")
            else:
                args["softness"] = float(softness)
        return _topaz_run(endpoint, args, dur, "topaz_generative")


class TopazVideoCreative:
    """Topaz Creative (Astra 2) — самый «дорисовывающий» тир: изобретает
    детали, которых в исходнике не было, и может идти по текстовому промпту.
    Модель часто сама уводит результат в свои нативные разрешения, обычно 4K,
    даже если запросить другой коэффициент.

    Промпт ограничен роликами до 450 кадров. creativity управляет объёмом
    выдумки, realism смещает её в сторону фотореализма, sharp — резкость.
    Цена кусается: $0.30 за секунду до 1080p и $0.50 на 4K при 30 fps."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "upscale_factor": _TOPAZ_FACTOR_INPUT,
                "H264_output": _TOPAZ_H264_INPUT,
            },
            "optional": {
                "prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "чем вести дорисовку; работает на роликах "
                               "не длиннее 450 кадров"}),
                "creativity": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0,
                                         "step": 0.05,
                                         "tooltip": "-1 = дефолт (0.5)"}),
                "realism": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0,
                                      "step": 0.05, "tooltip": "-1 = не задавать"}),
                "sharp": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0,
                                    "step": 0.05, "tooltip": "-1 = дефолт (0.5)"}),
                "target_fps": _TOPAZ_FPS_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, video, upscale_factor=2.0, H264_output=True, prompt="",
                creativity=-1.0, realism=-1.0, sharp=-1.0, target_fps=0):
        _require_deps()
        url, dur, w, h = _topaz_prepare(video, upscale_factor)
        endpoint = "topaz/upscale/video/creative"
        print(f"[fal {endpoint}] Astra 2, ориентировочная стоимость: "
              + _topaz_cost2(_TOPAZ_CREATIVE_RATE, w, h, upscale_factor, dur,
                             target_fps))
        args = {"video_url": url, "upscale_factor": float(upscale_factor),
                "H264_output": bool(H264_output)}
        if prompt.strip():
            args["prompt"] = prompt
            fps = target_fps if target_fps and target_fps > 0 else 30
            if dur and dur * fps > 450:
                print(f"[fal] промпт у Astra 2 работает на роликах до 450 кадров, "
                      f"а здесь примерно {int(dur * fps)} — fal может его "
                      f"проигнорировать или отклонить запрос")
        if target_fps and target_fps > 0:
            args["target_fps"] = int(target_fps)
        for name, val in (("creativity", creativity), ("realism", realism),
                          ("sharp", sharp)):
            if val is not None and val >= 0:
                args[name] = float(val)
        return _topaz_run(endpoint, args, dur, "topaz_creative")


# --- ByteDance Video Upscaler -------------------------------------------------

_BD_RES = ["1080p", "2k", "4k", "6k", "8k"]
_BD_PRESETS = ["general", "ugc", "short_series", "aigc", "old_film"]
_BD_TIERS = ["standard", "fast", "pro"]
_BD_BITS = ["8", "10", "12"]
# $ за секунду результата при 30 fps, тир standard; pro дороже в 10 раз,
# 60 fps удваивает. Для 6k/8k fal тариф не публикует.
_BD_RATE = {"1080p": 0.0072, "2k": 0.0144, "4k": 0.0288}


class BytedanceVideoUpscale:
    """ByteDance Video Upscaler — апскейл до 8K с пресетами под тип материала
    и выводом в 10 или 12 бит. Единственный в паке, кто даёт больше восьми бит
    на выходе: для грейдинга запас принципиально другой (динамический диапазон
    это не расширяет — HDR из SDR по-прежнему не делается).

    Пресеты: `aigc` под сгенерированное видео, `old_film` под реставрацию,
    `ugc` и `short_series` под короткий формат, `general` universal.
    Тир `pro` нужен для 10 и 12 бит и стоит вдесятеро дороже.
    Цена standard при 30 fps: $0.0072 / $0.0144 / $0.0288 за секунду
    (1080p / 2K / 4K) — на порядок дешевле FLUX Video Upscale."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "target_resolution": (_BD_RES, {"default": "1080p"}),
                "enhancement_preset": (_BD_PRESETS, {
                    "default": "general",
                    "tooltip": "aigc — для сгенерированного видео, "
                               "old_film — для реставрации плёнки"}),
                "enhancement_tier": (_BD_TIERS, {
                    "default": "standard",
                    "tooltip": "pro дороже в 10 раз и обязателен для 10/12 бит"}),
            },
            "optional": {
                "target_fps": ("INT", {
                    "default": 0, "min": 0, "max": 120,
                    "tooltip": "0 — взять частоту исходника (сам fal без этого "
                               "ставит 30 и дорисовывает кадры). fal принимает "
                               "24–120 fps. Выше 30 fps тариф удваивается"}),
                "fidelity": (["high", "medium"], {"default": "high"}),
                "bit_depth": (_BD_BITS, {
                    "default": "8",
                    "tooltip": "10 и 12 бит работают только на тире pro"}),
                "scale_ratio": ("FLOAT", {
                    "default": 0.0, "min": 0.0, "max": 10.0, "step": 0.1,
                    "tooltip": "0 — не использовать. Если задан, перекрывает "
                               "target_resolution; потолок всё равно 4K"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, video, target_resolution="1080p",
                enhancement_preset="general", enhancement_tier="standard",
                target_fps=0, fidelity="high", bit_depth="8", scale_ratio=0.0):
        _require_deps()
        if bit_depth != "8" and enhancement_tier != "pro":
            raise RuntimeError(
                f"{bit_depth}-битный вывод доступен только на тире pro, а сейчас "
                f"выбран {enhancement_tier}. Переключи enhancement_tier на pro "
                f"(он дороже в 10 раз) или верни bit_depth в 8.")
        if scale_ratio and 0 < scale_ratio < 1.1:
            raise RuntimeError(
                f"scale_ratio принимает значения от 1.1 до 10, а задано "
                f"{scale_ratio}. Поставь 0, чтобы использовать target_resolution.")
        if 0 < target_fps < 24:
            raise RuntimeError(
                f"target_fps принимает значения от 24 до 120, а задано "
                f"{target_fps}. Поставь 0, чтобы взять частоту исходника.")

        url, dur, w, h, src_fps = _upload_video_input_ex(
            video, label="видео для апскейла", min_duration=None)
        args = {
            "video_url": url,
            "enhancement_preset": enhancement_preset,
            "enhancement_tier": enhancement_tier,
            "fidelity": fidelity,
            "bit_depth": int(bit_depth),     # API ждёт число, не строку
        }
        if scale_ratio and scale_ratio >= 1.1:
            args["scale_ratio"] = float(scale_ratio)
            if w and h and int(h * scale_ratio) > 2160:
                print("[fal] scale_ratio ограничен 4K — fal понизит коэффициент")
        else:
            args["target_resolution"] = target_resolution
        # У этого эндпоинта target_fps по умолчанию 30: без явного значения
        # 24-кадровый исходник вернётся в 30 кадрах с дорисованными кадрами.
        if target_fps and target_fps > 0:
            out_fps = float(target_fps)
        elif src_fps and src_fps < 24:
            out_fps = 24.0                       # ниже 24 fps fal не принимает
            print(f"[fal] ВНИМАНИЕ: исходник {src_fps:g} fps, а fal принимает "
                  f"от 24 — отправляю 24, недостающие кадры fal дорисует")
        elif src_fps:
            out_fps = round(src_fps, 3)          # 23.976 остаётся 23.976
            print(f"[fal] частота исходника {out_fps:g} fps — отправляю её явно, "
                  f"иначе fal пересчитает ролик в 30 fps")
        else:
            out_fps = None
            print("[fal] ВНИМАНИЕ: частоту исходника прочитать не удалось, а без "
                  "неё fal отдаст 30 fps. Задай target_fps вручную, если исходник "
                  "в другой частоте")
        if out_fps:
            args["target_fps"] = out_fps

        endpoint = "fal-ai/bytedance-upscaler/upscale/video"
        rate = _BD_RATE.get(target_resolution)
        if scale_ratio and scale_ratio >= 1.1:
            rate = None                      # цель считает fal, тир заранее неясен
        if rate and dur:
            if enhancement_tier == "pro":
                rate *= 10
            rate *= max(1.0, (out_fps or 30) / 30.0)
            cost = f"~${rate * dur:.3f}"
        elif target_resolution in ("6k", "8k"):
            cost = "тариф fal для 6K и 8K не опубликован"
        else:
            cost = "оценка недоступна"
        print(f"[fal {endpoint}] {target_resolution}, пресет "
              f"{enhancement_preset}, тир {enhancement_tier}, {bit_depth} бит"
              + (f", {out_fps:g} fps" if out_fps else "")
              + (f", {dur:.1f} с" if dur else "")
              + f", ориентировочная стоимость: {cost}")

        result = _run_request(endpoint, args, est_seconds=60 + (dur or 10) * 12)
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        res = _finish(out["url"], "bytedance_upscale")
        info = _probe_codec_info(res[2])
        if info:
            codec, profile, pix_fmt = info
            got = _bits_from_pix_fmt(pix_fmt)
            print(f"[fal {endpoint}] результат: {codec}"
                  + (f" {profile}" if profile else "")
                  + f", {pix_fmt} ({got} бит)")
            if got < int(bit_depth):
                print(f"[fal] ВНИМАНИЕ: запрошено {bit_depth} бит, а пришло {got}")
            if got > 8:
                print(f"[fal] мастер в {got} бит: {res[2]}\n"
                      f"      выход video внутри графа ComfyUI — 8-битный, для "
                      f"грейдинга бери файл по local_path. Многие плееры и "
                      f"монтажки такой HEVC не открывают — надёжнее перегнать в "
                      f"16-битный TIFF-сиквенс:\n"
                      f"      ffmpeg -i \"{res[2]}\" -pix_fmt rgb48le кадр_%05d.tif")
        return res


# ---------------------------------------------------------------------------
# Интерполяция кадров и SDR->HDR: Topaz Interpolate, FILM / RIFE, Topaz Hyperion
# ---------------------------------------------------------------------------

_INTERP_CATEGORY = "fal/Video Tools"
_TOPAZ_INTERP_MODELS = ["Apollo", "Chronos", "Aion"]
# $ за сгенерированный кадр. fal: 10 с 30->60 fps (300 новых кадров) =
# $0.30 / $0.60 у Apollo и Chronos (1080p / 4K), $0.50 / $1.70 у Aion.
_TOPAZ_INTERP_RATE = {
    "Apollo": {"1080p": 0.30 / 300, "4K": 0.60 / 300},
    "Chronos": {"1080p": 0.30 / 300, "4K": 0.60 / 300},
    "Aion": {"1080p": 0.50 / 300, "4K": 1.70 / 300},
}
# Hyperion 2.5, $ за секунду при 30 fps: $2.40 / $5.10 за 10 с
_TOPAZ_HDR_RATE = {"1080p": 0.24, "4K": 0.51}


def _probe_output_info(path):
    """Что реально пришло: fps, число кадров, звук, кодек, pix_fmt и теги
    цвета (primaries / transfer / matrix). Любое поле может быть None."""
    info = {}
    try:
        import av
        with av.open(path) as c:
            v = c.streams.video[0]
            cc = v.codec_context
            rate = v.average_rate or v.guessed_rate
            info["fps"] = float(rate) if rate else None
            info["frames"] = v.frames or None
            info["audio"] = bool(c.streams.audio)
            info["codec"] = cc.name
            info["profile"] = cc.profile or None
            info["pix_fmt"] = cc.pix_fmt
            info["size"] = (cc.width, cc.height)
            for k in ("color_primaries", "color_trc", "colorspace"):
                info[k] = getattr(cc, k, None)
    except Exception:
        pass
    return info


def _log_output_info(endpoint, info):
    if not info:
        return
    parts = []
    if info.get("codec"):
        parts.append(info["codec"] + (f" {info['profile']}" if info.get("profile") else ""))
    if info.get("pix_fmt"):
        parts.append(f"{info['pix_fmt']} ({_bits_from_pix_fmt(info['pix_fmt'])} бит)")
    if info.get("size"):
        parts.append("%dx%d" % info["size"])
    if info.get("fps"):
        parts.append(f"{info['fps']:g} fps")
    if info.get("frames"):
        parts.append(f"{info['frames']} кадров")
    if "audio" in info:
        parts.append("со звуком" if info["audio"] else "без звука")
    print(f"[fal {endpoint}] результат: " + ", ".join(parts))


def _interp_tier(h):
    return "4K" if h and h > 1080 else "1080p"


class TopazFrameInterpolation:
    """Topaz Interpolate — интерполяция кадров и слоумо моделями Apollo,
    Chronos и Aion: смена частоты до 120 fps и замедление до 8x.
    Разрешение остаётся как у исходника, ролик до 5 минут.

    Chronos — классика для перевода частоты, Apollo лучше держит
    нелинейное движение и слоумо, Aion — новейшая и самая дорогая.
    target_fps = 0 — удвоить частоту исходника (24 -> 48).
    slowdown_factor > 1 — замедление: ролик станет во столько же раз длиннее.
    Цена по новым кадрам: 10 с 30->60 fps — $0.30 / $0.60 у Apollo и
    Chronos (1080p / 4K), $0.50 / $1.70 у Aion."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "model": (_TOPAZ_INTERP_MODELS, {"default": "Apollo"}),
                "target_fps": ("INT", {
                    "default": 0, "min": 0, "max": 120,
                    "tooltip": "0 — удвоить частоту исходника. fal принимает "
                               "16–120 fps. Кратные частоты (24->48) дают "
                               "предсказуемые кадры"}),
                "slowdown_factor": ("INT", {
                    "default": 1, "min": 1, "max": 8,
                    "tooltip": "1 — только смена частоты; 2..8 — слоумо, "
                               "дорисованные кадры тоже оплачиваются"}),
                "H264_output": _TOPAZ_H264_INPUT,
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "interpolate"
    CATEGORY = _INTERP_CATEGORY

    def interpolate(self, video, model="Apollo", target_fps=0,
                    slowdown_factor=1, H264_output=True):
        _require_deps()
        endpoint = "topaz/interpolate/video"
        if 0 < target_fps < 16:
            raise RuntimeError(
                f"target_fps принимает значения от 16 до 120, а задано "
                f"{target_fps}. Поставь 0, чтобы удвоить частоту исходника.")
        url, dur, w, h, src_fps = _upload_video_input_ex(
            video, label="видео для интерполяции", min_duration=None)
        if dur is not None and dur > _TOPAZ_MAX_INPUT_SEC:
            raise RuntimeError(
                f"На входе {dur / 60:.1f} мин, а Topaz принимает ролики не "
                f"длиннее 5 минут. Нарежь на куски.")

        if target_fps and target_fps > 0:
            out_fps = int(target_fps)
        elif src_fps and src_fps * 2 < 16:
            k = int(-(-16 // src_fps))           # ниже 16 fps fal не принимает
            out_fps = int(round(src_fps * k))
            print(f"[fal] ВНИМАНИЕ: исходник {src_fps:g} fps, удвоение ниже 16, "
                  f"а fal принимает от 16 — отправляю x{k}: {out_fps} fps")
        elif src_fps:
            out_fps = min(120, int(round(src_fps * 2)))
            print(f"[fal] target_fps = 0: исходник {src_fps:g} fps -> "
                  f"отправляю {out_fps}")
        else:
            raise RuntimeError(
                "Частоту исходника прочитать не удалось — задай target_fps "
                "вручную.")
        if (slowdown_factor or 1) <= 1 and src_fps and out_fps <= src_fps + 0.01:
            raise RuntimeError(
                f"target_fps {out_fps} не выше частоты исходника "
                f"({src_fps:g} fps) — интерполировать нечего. Подними "
                f"target_fps или включи slowdown_factor.")
        if src_fps and abs(out_fps / src_fps - round(out_fps / src_fps)) > 0.01:
            print(f"[fal] {src_fps:g} -> {out_fps} fps — частота не кратная, "
                  f"исходные кадры не попадут ровно в сетку выхода")

        args = {"video_url": url, "model": model, "target_fps": out_fps,
                "H264_output": bool(H264_output)}
        if slowdown_factor and slowdown_factor > 1:
            args["slowdown_factor"] = int(slowdown_factor)

        cost = "оценка недоступна"
        if dur and src_fps:
            slow = max(1, int(slowdown_factor or 1))
            new_frames = max(0.0, dur * slow * out_fps - dur * src_fps)
            per = _TOPAZ_INTERP_RATE[model][_interp_tier(h)]
            cost = f"~${per * new_frames:.2f} ({int(new_frames)} новых кадров" \
                   + (", слоумо — оценка грубая" if slow > 1 else "") + ")"
            print(f"[fal {endpoint}] {model}: {src_fps:g} -> {out_fps} fps"
                  + (f", замедление {slow}x -> {dur * slow:.2f} с" if slow > 1 else "")
                  + f", ожидаю ~{int(round(dur * slow * out_fps))} кадров")
        print(f"[fal {endpoint}] ориентировочная стоимость: {cost}")

        result = _run_request(endpoint, args,
                              est_seconds=60 + int((dur or 10) * (slowdown_factor or 1) * 6))
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        res = _finish(out["url"], "topaz_interp")
        _log_output_info(endpoint, _probe_output_info(res[2]))
        return res


_FILM_QUALITY = ["high", "maximum", "medium", "low"]
_FILM_WRITE = ["balanced", "fast", "small"]


class FrameInterpolationFILM:
    """FILM / RIFE — дешёвая интерполяция кадров ($0.0013 за секунду
    вычислений). FILM лучше переносит крупные смещения, RIFE быстрее.
    Оба заметно грубее Topaz на окклюзиях и тонких деталях — годятся для
    черновиков, превью и анимации.

    num_frames — сколько кадров вставить между соседними: 1 удваивает
    частоту, 3 — учетверяет, больше 4 fal не принимает. output_fps = 0 —
    частота считается сама (исходник × (num_frames + 1)); другое число
    (до 60) — выход в этой частоте, то есть слоумо или ускорение.
    use_scene_detection не смешивает кадры через склейки. video_quality
    и video_write_mode — только у FILM."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "model": (["FILM", "RIFE"], {"default": "FILM"}),
                "num_frames": ("INT", {
                    "default": 1, "min": 1, "max": 4,
                    "tooltip": "кадров между каждой парой исходных: 1 = x2 fps, "
                               "4 = x5 (больше fal не принимает)"}),
                "use_scene_detection": ("BOOLEAN", {
                    "default": True,
                    "tooltip": "не интерполировать через склейки"}),
            },
            "optional": {
                "output_fps": ("INT", {
                    "default": 0, "min": 0, "max": 60,
                    "tooltip": "0 — исходник × (num_frames + 1). Своё число "
                               "(fal принимает 1–60) меняет скорость: 24 при "
                               "x2 кадров = слоумо 2x"}),
                "loop": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "дорисовать переход от последнего кадра к первому"}),
                "video_quality": (_FILM_QUALITY, {
                    "default": "high", "tooltip": "только FILM"}),
                "video_write_mode": (_FILM_WRITE, {
                    "default": "balanced", "tooltip": "только FILM"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "interpolate"
    CATEGORY = _INTERP_CATEGORY

    def interpolate(self, video, model="FILM", num_frames=1,
                    use_scene_detection=True, output_fps=0, loop=False,
                    video_quality="high", video_write_mode="balanced"):
        _require_deps()
        endpoint = "fal-ai/film/video" if model == "FILM" else "fal-ai/rife/video"
        url, dur, w, h, src_fps = _upload_video_input_ex(
            video, label="видео для интерполяции", min_duration=None)
        k = int(num_frames) + 1
        args = {
            "video_url": url,
            "num_frames": int(num_frames),
            "use_scene_detection": bool(use_scene_detection),
            "loop": bool(loop),
        }
        if output_fps and output_fps > 0:
            args["use_calculated_fps"] = False
            args["fps"] = int(output_fps)
            fps_note = f"{int(output_fps)} fps"
            if src_fps:
                speed = output_fps / (src_fps * k)
                fps_note += (f" (скорость x{speed:.2f} — "
                             + ("слоумо" if speed < 0.99 else
                                "ускорение" if speed > 1.01 else "как в исходнике")
                             + ")")
        else:
            args["use_calculated_fps"] = True
            fps_note = (f"~{src_fps * k:g} fps (исходник x{k})" if src_fps
                        else f"исходник x{k}")
        if model == "FILM":
            args["video_quality"] = video_quality
            args["video_write_mode"] = video_write_mode
        print(f"[fal {endpoint}] +{num_frames} кадр(а) между соседними, выход "
              f"{fps_note}; цена $0.0013 за секунду вычислений — заранее не "
              f"оценить, обычно центы")

        result = _run_request(endpoint, args, est_seconds=60 + int((dur or 10) * k * 3))
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        res = _finish(out["url"], f"{model.lower()}_interp")
        info = _probe_output_info(res[2])
        _log_output_info(endpoint, info)
        if (src_fps and not (output_fps and output_fps > 0) and info.get("fps")
                and abs(info["fps"] - src_fps * k) > 0.05):
            print(f"[fal] ВНИМАНИЕ: ожидал {src_fps * k:g} fps, пришло "
                  f"{info['fps']:g} — задай output_fps явно")
        return res


class TopazSDRtoHDR:
    """Topaz SDR to HDR (Hyperion 2.5) — перевод SDR-видео в HDR.
    Разрешение и частота сохраняются, ролик до 5 минут.

    mp4 — 10-битный H.265 HDR10; prores — 10-битный ProRes 422 HQ в .mov,
    его Topaz рекомендует для грейдинга (файлы намного больше). Цена одна:
    при 30 fps $2.40 за 10 с до 1080p и $5.10 в 4K. Настроек пиковой
    яркости нет. Выход video внутри ComfyUI 8-битный и без HDR — для
    грейдинга бери файл по local_path."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "output_format": (["prores", "mp4"], {
                    "default": "prores",
                    "tooltip": "prores — ProRes 422 HQ 10 бит (.mov) для "
                               "грейдинга; mp4 — H.265 HDR10 10 бит"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "convert"
    CATEGORY = _INTERP_CATEGORY

    def convert(self, video, output_format="prores"):
        _require_deps()
        endpoint = "topaz/sdr-to-hdr/video"
        url, dur, w, h, src_fps = _upload_video_input_ex(
            video, label="SDR-видео", min_duration=None)
        if dur is not None and dur > _TOPAZ_MAX_INPUT_SEC:
            raise RuntimeError(
                f"На входе {dur / 60:.1f} мин, а Topaz принимает ролики не "
                f"длиннее 5 минут. Нарежь на куски.")
        cost = "оценка недоступна"
        if dur:
            rate = _TOPAZ_HDR_RATE[_interp_tier(h)]
            mult = max(1.0, (src_fps or 30) / 30.0)
            cost = (f"~${rate * dur * mult:.2f} ({dur:.1f} с"
                    + (f", {src_fps:g} fps — тариф пересчитан, оценка грубая"
                       if mult > 1 else "") + ")")
        print(f"[fal {endpoint}] Hyperion 2.5, {output_format}, "
              f"ориентировочная стоимость: {cost}")

        result = _run_request(endpoint, {"video_url": url,
                                         "output_format": output_format},
                              est_seconds=60 + int((dur or 10) * 15))
        out = (result or {}).get("video") or {}
        if not out.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        ext = ".mov" if output_format == "prores" else None
        res = _finish(out["url"], "topaz_hdr", ext)
        info = _probe_output_info(res[2])
        _log_output_info(endpoint, info)
        def _name(table, v):
            try:
                v = int(v)
            except (TypeError, ValueError):
                return v
            return table.get(v, v)
        prim = _name({1: "BT.709", 2: "не указаны", 9: "BT.2020"},
                     info.get("color_primaries"))
        trc = _name({1: "BT.709 (SDR!)", 2: "не указана", 14: "BT.2020 10-бит",
                     16: "PQ (SMPTE ST 2084)", 18: "HLG (ARIB STD-B67)"},
                    info.get("color_trc"))
        mtx = _name({1: "BT.709", 2: "не указана", 9: "BT.2020 NCL"},
                    info.get("colorspace"))
        if info.get("color_trc") is not None:
            print(f"[fal {endpoint}] теги цвета: primaries {prim}, "
                  f"transfer {trc}, matrix {mtx}")
            if trc == "не указана":
                print("[fal] ВНИМАНИЕ: теги HDR в файле не проставлены — при "
                      "импорте назначь Rec.2020 / PQ вручную")
        print(f"[fal] HDR-мастер: {res[2]}\n"
              f"      превью в ComfyUI будет тусклым и 8-битным — это нормально. "
              f"В Resolve/Nuke интерпретируй файл как Rec.2100 PQ (если теги не "
              f"указывают иное).")
        return res



# ---------------------------------------------------------------------------
# Happy Wan (Alibaba) — t2v, i2v, reference, edit и extend; уровни standard/prime
# ---------------------------------------------------------------------------

HAPPY_ASPECTS = ["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]
# $ за секунду выхода; входное видео у edit/extend — по тарифу ×0.6
_HAPPY_RATE = {"standard": {"480p": 0.05, "720p": 0.10, "1080p": 0.20},
               "prime": {"480p": 0.068, "720p": 0.14, "1080p": 0.28}}


class HappyWanVideo:
    """Happy Wan (Alibaba) через fal — видео со звуком, 480p/720p/1080p.
    Задача выбирается виджетами tier и task:

    • generate — без медиа text-to-video, с image — image-to-video
      (плюс end_image как последний кадр);
    • reference — до 50 картинок, 10 видео и 10 аудио (картинки и аудио
      бесплатны, видео-референсы оплачиваются);
    • edit — правка исходного ролика по промпту (свои картинки и аудио
      допустимы);
    • extend — продолжение ролика; результат — только новый сегмент.

    Все четыре режима есть и у standard, и у prime; prime дороже за секунду,
    но даёт последний кадр в i2v и до 45 с.

    duration = 0 — модель выберет саму длину; у prime до 45 с. Цена
    $0.05/0.10/0.20 за секунду (prime $0.068/0.14/0.28); у edit и extend
    оплачивается и длительность исходного ролика по тарифу ×0.6.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "prime"], {"default": "standard", "tooltip":
                                                 "prime: i2v с последним кадром, reference, edit, extend; дороже"}),
                "task": (["generate", "reference", "edit", "extend"], {
                    "default": "generate",
                    "tooltip": "reference/edit/extend доступны только у prime"}),
                "resolution": (["1080p", "720p", "480p"], {"default": "1080p"}),
                "aspect_ratio": (HAPPY_ASPECTS, {"default": "adaptive"}),
                "audio": ("BOOLEAN", {"default": True}),
                "duration": ("INT", {"default": 5, "min": 0, "max": 45,
                                     "tooltip": "0 = модель выберет сама"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр; нужен image"}),
                "images_batch": ("IMAGE", {"tooltip":
                                           "батч референсов (reference): каждый кадр — отдельный референс"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_video_1": ("VIDEO",),
                "reference_video_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_audio_1": ("AUDIO",),
                "reference_audio_urls": ("STRING", {"multiline": True, "default": ""}),
                "source_video": ("VIDEO", {"tooltip": "исходник для edit / extend"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("FLOAT",)
    RETURN_NAMES = RETURN_NAMES + ("duration",)
    FUNCTION = "generate"
    CATEGORY = "fal/Wan"

    def generate(self, prompt, tier="standard", task="generate", resolution="1080p",
                 aspect_ratio="adaptive", audio=True, duration=5, image=None,
                 end_image=None, images_batch=None, reference_1=None,
                 reference_2=None, reference_3=None, reference_4=None,
                 reference_urls="", reference_video_1=None,
                 reference_video_urls="", reference_audio_1=None,
                 reference_audio_urls="", source_video=None):
        _require_deps()
        prime = tier == "prime"
        if task in ("edit", "extend") and source_video is None:
            raise RuntimeError(
                f"Happy Wan {task}: подключи исходный ролик в source_video.")
        if end_image is not None and image is None:
            raise RuntimeError("Happy Wan: end_image работает только вместе с image.")

        args = {"prompt": prompt, "resolution": resolution,
                "aspect_ratio": aspect_ratio, "audio": bool(audio)}
        if duration > 0:
            args["duration"] = int(duration)

        input_secs = 0.0
        if task in ("edit", "extend"):
            url, dur, _, _, _ = _upload_video_input_ex(
                source_video, label="исходник", min_duration=0.0)
            args["video_url"] = url
            input_secs = dur or 0.0
            endpoint = (f"alibaba/happy-wan/{'prime/' if prime else ''}"
                        f"{'edit' if task == 'edit' else 'extend'}-video")
        elif task == "reference":
            img_refs = (_upload_image_input(images_batch, 50)
                        if images_batch is not None else [])
            for r in (reference_1, reference_2, reference_3, reference_4):
                if r is not None and len(img_refs) < 50:
                    img_refs += _upload_image_input(r, 50 - len(img_refs))
            img_refs += _resolve_media_list(reference_urls, 50 - len(img_refs))
            vid_refs, vid_secs = [], 0.0
            if reference_video_1 is not None:
                vurl, vdur, _, _, _ = _upload_video_input_ex(
                    reference_video_1, label="видео-референс", min_duration=0.0)
                vid_refs.append(vurl)
                vid_secs += vdur or 0.0
            vid_refs += _resolve_media_list(reference_video_urls, 10 - len(vid_refs))
            aud_refs = []
            if reference_audio_1 is not None:
                aud_refs.append(_upload_audio_input(reference_audio_1))
            aud_refs += _resolve_media_list(reference_audio_urls, 10 - len(aud_refs))
            if not (img_refs or vid_refs or aud_refs):
                raise RuntimeError(
                    "Happy Wan reference: подключи хотя бы один референс — картинку, "
                    "видео или аудио.")
            if vid_secs > 45.05:
                raise RuntimeError(
                    f"Happy Wan reference: видео-референсы суммарно {vid_secs:.1f} с — "
                    f"лимит 45 с.")
            if img_refs:
                args["reference_image_urls"] = img_refs
            if vid_refs:
                args["reference_video_urls"] = vid_refs
            if aud_refs:
                args["reference_audio_urls"] = aud_refs
            input_secs = vid_secs
            endpoint = (f"alibaba/happy-wan/{'prime/' if prime else ''}"
                        f"reference-to-video")
            print(f"[fal happy-wan] референсы: {len(img_refs)} картинок / "
                  f"{len(vid_refs)} видео / {len(aud_refs)} аудио")
        elif image is not None:
            args["start_image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            endpoint = f"alibaba/happy-wan/{'prime/' if prime else ''}image-to-video"
        else:
            endpoint = f"alibaba/happy-wan/{'prime/' if prime else ''}text-to-video"

        secs = int(duration) if duration > 0 else 5
        rate = _HAPPY_RATE["prime" if prime else "standard"].get(resolution, 0.10)
        cost = rate * secs + rate * 0.6 * input_secs
        tail = (f", вход {input_secs:.1f} с" if input_secs else "")
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.2f} "
              f"({secs} с, {resolution}, {tier}, task = {task}{tail})")
        result = _run_request(endpoint, args, est_seconds=secs * 8 + 120) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        real = result.get("duration")
        return _finish(video["url"], "happy_wan") + (float(real or secs),)


# ---------------------------------------------------------------------------
# Nano Banana 3 (Google) — 1K–8K, слои SVG, веб-поиск
# ---------------------------------------------------------------------------

NB3_ASPECTS = ["auto", "21:9", "16:9", "3:2", "4:3", "5:4", "1:1", "4:5",
               "3:4", "2:3", "9:16", "4:1", "1:4", "8:1", "1:8"]
NB3_RES = ["1K", "2K", "4K", "8K"]
# $ за картинку у fal (токены Google + наценка fal), по разрешению
_NB3_PRICE = {"1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002}


class NanoBanana3:
    """Nano Banana 3 (Google) через fal. Без картинок — text-to-image, с
    images_batch / image_1..4 / extra_image_urls — edit (до 14 референсов,
    ссылки в промпте по порядку). До 8K, экстремальные пропорции 8:1 и 1:8,
    прозрачный фон, веб- и графический поиск для актуальных данных.

    thinking_level управляет размышлением до генерации: minimal дешевле,
    high помогает сложным композициям (4K и 8K на high могут считаться
    несколько минут). В edit можно подключить mask (белое = править), видео
    (video_url) и PDF (pdf_url) как контекст.

    Цена токенная: ≈$0.040 (1K), $0.059 (2K), $0.133 (4K), $0.400 (8K).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (NB3_RES, {"default": "1K"}),
                "aspect_ratio": (NB3_ASPECTS, {"default": "auto"}),
                "thinking_level": (["medium", "minimal", "high"], {"default": "medium"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
                "background": (["auto", "opaque", "transparent"], {"default": "auto",
                                                                   "tooltip": "transparent требует png"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс"}),
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "mask": ("MASK", {"tooltip": "белое = область правки (только edit)"}),
                "video_url": ("STRING", {"default": "", "tooltip": "видео как контекст (edit)"}),
                "pdf_url": ("STRING", {"default": "", "tooltip": "PDF как контекст (edit)"}),
                "system_prompt": ("STRING", {"multiline": True, "default": ""}),
                "enable_web_search": ("BOOLEAN", {"default": False}),
                "enable_image_search": ("BOOLEAN", {"default": False}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls", "description")
    FUNCTION = "generate"
    CATEGORY = "fal/Nano Banana"

    def generate(self, prompt, resolution="1K", aspect_ratio="auto",
                 thinking_level="medium", num_images=1, background="auto",
                 images_batch=None, image_1=None, image_2=None, image_3=None,
                 image_4=None, extra_image_urls="", mask=None, video_url="",
                 pdf_url="", system_prompt="", enable_web_search=False,
                 enable_image_search=False, safety_tolerance="4",
                 output_format="png", seed=-1):
        _require_deps()
        urls = (_upload_image_input(images_batch, 14)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 14:
                urls += _upload_image_input(img, 14 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 14 - len(urls))
        if background == "transparent" and output_format == "jpeg":
            print("[fal nano-banana-3] jpeg не умеет прозрачность — ставлю png")
            output_format = "png"

        args = {
            "prompt": prompt,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "thinking_level": thinking_level,
            "num_images": num_images,
            "background": background,
            "safety_tolerance": safety_tolerance,
            "output_format": output_format,
        }
        if system_prompt.strip():
            args["system_prompt"] = system_prompt
        if enable_web_search:
            args["enable_web_search"] = True
        if enable_image_search:
            args["enable_image_search"] = True
        _seed_arg(args, seed)
        if mask is not None and not urls:
            raise RuntimeError(
                "Nano Banana 3: маска задаёт область правки у первой картинки — "
                "подключи картинку (image_1 или images_batch).")
        editing = bool(urls or video_url.strip() or pdf_url.strip())
        if editing:
            if urls:
                args["image_urls"] = urls
            if mask is not None:
                args["mask_url"] = _mask_to_url(mask)
            if video_url.strip():
                args["video_url"] = video_url.strip()
            if pdf_url.strip():
                args["pdf_url"] = pdf_url.strip()
            endpoint = "google/nano-banana-3/edit"
        else:
            endpoint = "google/nano-banana-3"
        per = _NB3_PRICE.get(resolution, 0.0395)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per * num_images:.3f} "
              f"({num_images} шт, {resolution}, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=60 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        usage = result.get("usage") or {}
        if usage:
            print(f"[fal {endpoint}] токены: {json.dumps(usage, ensure_ascii=False)[:200]}")
        images, alpha = _download_images_rgba(img_urls)
        return images, alpha, "\n".join(img_urls), result.get("description") or ""


# ---------------------------------------------------------------------------
# FLUX.3 Klein — text-to-image (правка живёт в Flux3KleinEdit)
# ---------------------------------------------------------------------------

_KLEIN3_PRICE = [("square_hd", 0.009), ("square", 0.009),
                 ("landscape_4_3", 0.009), ("portrait_4_3", 0.009),
                 ("landscape_16_9", 0.009), ("portrait_16_9", 0.009)]


class Flux3KleinGenerate:
    """FLUX.3 Klein (Black Forest Labs) text-to-image. Модель обучена на
    подробных подписях: описывай кадр, свет, стиль. bounding_boxes — JSON
    раскладка объектов по боксам (доли 0–1). Сторона кадра 256–4096 px
    (нативные 4K). Цена $0.008–0.036 за картинку в зависимости от размера.

    Для правки по референсам — нода FLUX.3 Klein Edit.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (IMG_SIZES, {"default": "square_hd"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
            },
            "optional": {
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 16}),
                "bounding_boxes": ("STRING", {"multiline": True, "default": "",
                                              "tooltip": "JSON-список: description + box {x_min,y_min,x_max,y_max} 0–1"}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": True}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "prompt")
    FUNCTION = "generate"
    CATEGORY = "fal/FLUX"

    def generate(self, prompt, image_size="square_hd", num_images=1,
                 custom_width=0, custom_height=0, bounding_boxes="",
                 enable_prompt_expansion=True, output_format="png", seed=-1):
        _require_deps()
        if not prompt.strip():
            raise RuntimeError("FLUX.3 Klein: нужен prompt.")
        args = {"prompt": prompt, "num_images": num_images,
                "enable_prompt_expansion": bool(enable_prompt_expansion),
                "output_format": output_format}
        if custom_width > 0 and custom_height > 0:
            w = max(256, min(4096, (custom_width // 16) * 16))
            h = max(256, min(4096, (custom_height // 16) * 16))
            if (w, h) != (custom_width, custom_height):
                print(f"[fal flux-3-klein] размер поправлен на {w}x{h} "
                      f"(сторона 256–4096, кратна 16)")
            args["image_size"] = {"width": w, "height": h}
            px = w * h
        else:
            args["image_size"] = image_size
            px = _PRESET_PX.get(image_size, 1024 * 1024)
        if bounding_boxes.strip():
            try:
                boxes = json.loads(bounding_boxes)
            except ValueError as e:
                raise RuntimeError(f"bounding_boxes — не JSON: {e}") from e
            args["bounding_boxes"] = boxes if isinstance(boxes, list) else [boxes]
        _seed_arg(args, seed)
        per = 0.036 if px > 2_100_000 else (0.014 if px > 1_200_000 else 0.009)
        print(f"[fal blackforestlabs/flux-3/klein/text-to-image] ориентировочно: "
              f"~${per * num_images:.3f} ({num_images} шт, {px/1e6:.1f} МП)")
        result = _run_request("blackforestlabs/flux-3/klein/text-to-image", args,
                              est_seconds=20 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        return (_download_images_as_tensor(img_urls), "\n".join(img_urls),
                result.get("prompt") or "")


# ---------------------------------------------------------------------------
# BiRefNet v2 — вырезание фона
# ---------------------------------------------------------------------------

BIREFNET_MODELS = ["General Use (Light)", "General Use (Light 2K)",
                   "General Use (Heavy)", "Matting", "Portrait",
                   "General Use (Dynamic)"]
BIREFNET_RES = ["1024x1024", "2048x2048", "2304x2304"]


class BirefNetV2:
    """BiRefNet v2 — вырезание фона и сегментация. Возвращает картинку с
    прозрачным фоном (выход alpha, 1 = прозрачно) и, если включить
    output_mask, отдельную маску (1 = объект).

    model: General Use (Light) — обычные фото, Light 2K — крупные картинки,
    Heavy — сложные края, Matting — волосы и шерсть, Portrait — люди,
    Dynamic — универсальный. operating_resolution повышает точность на
    крупных источниках. Цена $0.000575 за секунду вычислений.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "model": (BIREFNET_MODELS, {"default": BIREFNET_MODELS[0]}),
                "operating_resolution": (BIREFNET_RES, {"default": "1024x1024"}),
            },
            "optional": {
                "refine_foreground": ("BOOLEAN", {"default": True}),
                "output_mask": ("BOOLEAN", {"default": True, "tooltip":
                                            "вернуть маску объекта отдельным выходом"}),
                "output_format": (["png", "webp", "gif"], {"default": "png"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "MASK", "STRING")
    RETURN_NAMES = ("image", "alpha", "mask", "image_url")
    FUNCTION = "remove"
    CATEGORY = "fal/Segmentation"

    def remove(self, image, model=BIREFNET_MODELS[0],
               operating_resolution="1024x1024", refine_foreground=True,
               output_mask=True, output_format="png"):
        _require_deps()
        url = _upload_image_input(image, 1)[0]
        args = {"image_url": url, "model": model,
                "operating_resolution": operating_resolution,
                "refine_foreground": bool(refine_foreground),
                "output_mask": bool(output_mask),
                "output_format": output_format}
        print(f"[fal fal-ai/birefnet/v2] {model}, {operating_resolution}, "
              f"~$0.0006/с вычислений")
        result = _run_request("fal-ai/birefnet/v2", args, est_seconds=20) or {}
        img = (result.get("image") or {}).get("url")
        if not img:
            raise RuntimeError(f"fal не вернул изображение: {result}")
        images, alpha = _download_images_rgba([img])
        mask = alpha.clone()
        m_url = (result.get("mask_image") or {}).get("url")
        if output_mask and m_url:
            try:
                import torch
                data = _download_bytes(m_url)
                pil = Image.open(io.BytesIO(data)).convert("L")
                arr = np.asarray(pil).astype(np.float32) / 255.0
                mask = torch.from_numpy(1.0 - arr)[None]   # 1 = объект
            except Exception as e:
                print(f"[fal birefnet] маску не удалось скачать ({type(e).__name__}), "
                      f"использую альфу вырезанной картинки")
        return images, alpha, mask, img


# ---------------------------------------------------------------------------
# Image Outpaint — дорисовка за границами кадра
# ---------------------------------------------------------------------------

class ImageOutpaint:
    """Image Outpaint — расширение кадра за границы. Задайте поля в пикселях
    (0–700 на сторону) и/или zoom_out_percentage: кадр уменьшается на этот
    процент, а пустое место дорисовывается (только новые области). prompt
    направляет дорисовку. Цена ≈$0.035 за мегапиксель результата.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "expand_left": ("INT", {"default": 0, "min": 0, "max": 700, "step": 16}),
                "expand_right": ("INT", {"default": 0, "min": 0, "max": 700, "step": 16}),
                "expand_top": ("INT", {"default": 0, "min": 0, "max": 700, "step": 16}),
                "expand_bottom": ("INT", {"default": 0, "min": 0, "max": 700, "step": 16}),
                "zoom_out_percentage": ("FLOAT", {"default": 0.0, "min": 0.0,
                                                  "max": 90.0, "step": 1.0}),
            },
            "optional": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "run"
    CATEGORY = "fal/Image"

    def run(self, image, expand_left=0, expand_right=0, expand_top=0,
            expand_bottom=0, zoom_out_percentage=0.0, prompt="",
            num_images=1, output_format="png", seed=-1):
        _require_deps()
        if not any((expand_left, expand_right, expand_top, expand_bottom))                 and zoom_out_percentage <= 0:
            raise RuntimeError(
                "Image Outpaint: задай expand_* в пикселях или zoom_out_percentage.")
        h, w = int(image.shape[1]), int(image.shape[2])
        out_w = w + expand_left + expand_right
        out_h = h + expand_top + expand_bottom
        if zoom_out_percentage > 0:
            k = 1 + zoom_out_percentage / 100.0
            out_w, out_h = int(w * k), int(h * k)
        args = {"image_url": _upload_image_input(image, 1)[0],
                "expand_left": int(expand_left), "expand_right": int(expand_right),
                "expand_top": int(expand_top), "expand_bottom": int(expand_bottom),
                "zoom_out_percentage": float(zoom_out_percentage),
                "num_images": int(num_images), "output_format": output_format}
        if prompt.strip():
            args["prompt"] = prompt
        _seed_arg(args, seed)
        mp = out_w * out_h / 1e6
        print(f"[fal fal-ai/image-apps-v2/outpaint] {w}x{h} -> ~{out_w}x{out_h} "
              f"({mp:.1f} МП), ориентировочно ~${0.035 * mp * num_images:.3f}")
        result = _run_request("fal-ai/image-apps-v2/outpaint", args, est_seconds=40) or {}
        urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(urls), "\n".join(urls)


# ---------------------------------------------------------------------------
# Recraft Crisp Upscale — фиксированная цена за картинку
# ---------------------------------------------------------------------------

class RecraftCrispUpscale:
    """Recraft Crisp Upscale — увеличение с проработкой мелких деталей и лиц.
    Фактор не задаётся: модель сама выбирает увеличение. Вход должен быть PNG,
    поэтому JPEG/WebP входы нода пересохраняет в PNG. $0.004 за картинку
    независимо от размера результата.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"image": ("IMAGE",)}}

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("image", "image_url")
    FUNCTION = "upscale"
    CATEGORY = "fal/Upscale"

    def upscale(self, image):
        _require_deps()
        pils = _tensor_batch_to_pil(image)
        if not pils:
            raise RuntimeError("Recraft Crisp Upscale: пустой IMAGE-вход.")
        img = pils[0]
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        print(f"[fal fal-ai/recraft/upscale/crisp] {img.size[0]}x{img.size[1]}, "
              f"ориентировочно ~$0.004")
        url = _upload_pil(img)
        result = _run_request("fal-ai/recraft/upscale/crisp",
                              {"image_url": url}, est_seconds=40) or {}
        out = (result.get("image") or {}).get("url")
        if not out:
            raise RuntimeError(f"fal не вернул изображение: {result}")
        return _download_single_image(out), out


# ---------------------------------------------------------------------------
# FLUX.2 [klein] 9B — t2i и edit (до 4 референсов)
# ---------------------------------------------------------------------------

class Flux2Klein9B:
    """FLUX.2 [klein] 9B (Black Forest Labs) через fal. Без картинок —
    text-to-image, с images_batch / image_1..4 / extra_image_urls — edit
    (до 4 референсов). Шагов инференса 4–8: больше — качественнее и дольше.
    Цена $0.009 за мегапиксель входа и выхода (t2i), $0.011 у edit.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (IMG_SIZES, {"default": "landscape_4_3"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
                "num_inference_steps": ("INT", {"default": 4, "min": 4, "max": 8}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip": "батч: каждый кадр — отдельный референс"}),
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "extra_image_urls": ("STRING", {"multiline": True, "default": ""}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "prompt")
    FUNCTION = "generate"
    CATEGORY = "fal/FLUX"

    def generate(self, prompt, image_size="landscape_4_3", num_images=1,
                 num_inference_steps=4, images_batch=None, image_1=None,
                 image_2=None, image_3=None, image_4=None, extra_image_urls="",
                 custom_width=0, custom_height=0, output_format="png", seed=-1):
        _require_deps()
        urls = (_upload_image_input(images_batch, 4)
                if images_batch is not None else [])
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(urls) < 4:
                urls += _upload_image_input(img, 4 - len(urls))
        urls += _resolve_media_list(extra_image_urls, 4 - len(urls))
        args = {"prompt": prompt, "num_images": num_images,
                "num_inference_steps": int(num_inference_steps),
                "output_format": output_format}
        if custom_width > 0 and custom_height > 0:
            args["image_size"] = {"width": custom_width, "height": custom_height}
            px = custom_width * custom_height
        else:
            args["image_size"] = image_size
            px = _PRESET_PX.get(image_size, 1024 * 1024)
        _seed_arg(args, seed)
        if urls:
            args["image_urls"] = urls
            endpoint = "fal-ai/flux-2/klein/9b/edit"
            cost = 0.011 * (px + len(urls) * 1024 * 1024) / 1e6 * num_images
        else:
            endpoint = "fal-ai/flux-2/klein/9b"
            cost = 0.009 * px / 1e6 * num_images
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${cost:.4f} "
              f"({num_images} шт, референсов: {len(urls)})")
        result = _run_request(endpoint, args, est_seconds=15 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        return (_download_images_as_tensor(img_urls), "\n".join(img_urls),
                result.get("prompt") or "")


# ---------------------------------------------------------------------------
# Z-Image Turbo — 6B text-to-image, $0.005 за мегапиксель
# ---------------------------------------------------------------------------

class ZImageTurbo:
    """Z-Image Turbo (Tongyi-MAI) — 6B text-to-image, 1–8 шагов инференса.
    acceleration = high ускоряет за счёт качества, none — максимальное
    качество. enable_prompt_expansion дописывает подробности (+$0.0025 за
    запрос). $0.005 за мегапиксель результата.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "image_size": (IMG_SIZES, {"default": "landscape_4_3"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 4}),
                "num_inference_steps": ("INT", {"default": 8, "min": 1, "max": 8}),
                "acceleration": (["regular", "none", "high"], {"default": "regular"}),
            },
            "optional": {
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 2048, "step": 16}),
                "enable_prompt_expansion": ("BOOLEAN", {"default": False, "tooltip":
                                                        "+$0.0025 за запрос"}),
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Z-Image"

    def generate(self, prompt, image_size="landscape_4_3", num_images=1,
                 num_inference_steps=8, acceleration="regular",
                 custom_width=0, custom_height=0, enable_prompt_expansion=False,
                 output_format="png", seed=-1):
        _require_deps()
        args = {"prompt": prompt, "num_images": num_images,
                "num_inference_steps": int(num_inference_steps),
                "acceleration": acceleration, "output_format": output_format,
                "enable_prompt_expansion": bool(enable_prompt_expansion)}
        if custom_width > 0 and custom_height > 0:
            args["image_size"] = {"width": custom_width, "height": custom_height}
            px = custom_width * custom_height
        else:
            args["image_size"] = image_size
            px = _PRESET_PX.get(image_size, 1024 * 1024)
        _seed_arg(args, seed)
        cost = 0.005 * px / 1e6 * num_images
        if enable_prompt_expansion:
            cost += 0.0025
        print(f"[fal fal-ai/z-image/turbo] ориентировочная стоимость: ~${cost:.4f} "
              f"({num_images} шт, {px/1e6:.1f} МП, {num_inference_steps} шагов)")
        result = _run_request("fal-ai/z-image/turbo", args,
                              est_seconds=10 * num_images) or {}
        img_urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not img_urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        return _download_images_as_tensor(img_urls), "\n".join(img_urls)



# ---------------------------------------------------------------------------
# Veo 3.1 (Google) — t2v и i2v, до 4K
# ---------------------------------------------------------------------------

VEO_DURATIONS = ["8s", "6s", "4s"]
VEO_RES = ["720p", "1080p", "4k"]
_VEO_RATE = {"720p": (0.20, 0.40), "1080p": (0.20, 0.40), "4k": (0.40, 0.60)}


class Veo31Video:
    """Veo 3.1 (Google) через fal. Без картинки — text-to-video, с image —
    image-to-video (первый кадр). Длительность 4, 6 или 8 с, 720p/1080p/4K,
    нативное аудио. negative_prompt и safety_tolerance (1 — строже всего)
    работают на обеих ветках; auto_fix пытается починить промпт, который
    заблокировала модерация.

    4K — первое мейнстрим-видео с настоящим 4K. Цена за секунду: $0.20
    (720p/1080p) без звука и $0.40 со звуком; 4K — $0.40 / $0.60.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "duration": (VEO_DURATIONS, {"default": "8s"}),
                "resolution": (VEO_RES, {"default": "1080p"}),
                "aspect_ratio": (["16:9", "9:16"], {"default": "16:9"}),
                "generate_audio": ("BOOLEAN", {"default": True, "tooltip":
                                               "звук удваивает цену"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
                "auto_fix": ("BOOLEAN", {"default": True, "tooltip":
                                         "чинить промпт, если модерация отклонила"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Veo"

    def generate(self, prompt, duration="8s", resolution="1080p",
                 aspect_ratio="16:9", generate_audio=True, image=None,
                 negative_prompt="", safety_tolerance="4", auto_fix=True, seed=-1):
        _require_deps()
        args = {"prompt": prompt, "duration": duration, "resolution": resolution,
                "aspect_ratio": aspect_ratio, "generate_audio": bool(generate_audio),
                "safety_tolerance": safety_tolerance, "auto_fix": bool(auto_fix)}
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        _seed_arg(args, seed)
        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            endpoint = "fal-ai/veo3.1/image-to-video"
        else:
            endpoint = "fal-ai/veo3.1"
        secs = int(duration.rstrip("s"))
        no_audio, with_audio = _VEO_RATE.get(resolution, (0.20, 0.40))
        per = with_audio if generate_audio else no_audio
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per * secs:.2f} "
              f"({secs} с, {resolution}, звук {'вкл' if generate_audio else 'выкл'})")
        result = _run_request(endpoint, args, est_seconds=secs * 20 + 120) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "veo31")


# ---------------------------------------------------------------------------
# Gemini Omni Flash 1.2 (Google) — t2v, i2v, reference, до 4K
# ---------------------------------------------------------------------------

OMNI_RES = ["720p", "1080p", "360p", "4k"]
_OMNI_RATE = {"360p": 0.0273, "720p": 0.0819, "1080p": 0.1229, "4k": 0.2457}


class GeminiOmniVideo:
    """Gemini Omni Flash 1.2 (Google) через fal — видео до 15 с, 360p–4K,
    нативное аудио включено. Без медиа — text-to-video; с image —
    image-to-video (первый и, по желанию, последний кадр: при наличии
    end_image длительность ограничена 10 с); с референсами — reference-to-video
    (до 10 картинок и 3 видео до 15 с каждое).

    Цена за секунду выхода: $0.0273 (360p), $0.0819 (720p), $0.1229 (1080p),
    $0.2457 (4K). Токены текста и размышлений fal считает сверху.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "resolution": (OMNI_RES, {"default": "720p"}),
                "aspect_ratio": (["16:9", "9:16"], {"default": "16:9"}),
                "duration": ("INT", {"default": 8, "min": 1, "max": 15}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр; тогда длина ≤10 с"}),
                "images_batch": ("IMAGE", {"tooltip":
                                           "батч референсов (reference-режим): каждый кадр — отдельный референс"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_video_1": ("VIDEO", {}),
                "reference_video_urls": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Gemini"

    def generate(self, prompt, resolution="720p", aspect_ratio="16:9",
                 duration=8, image=None, end_image=None, images_batch=None,
                 reference_1=None, reference_2=None, reference_3=None,
                 reference_4=None, reference_urls="", reference_video_1=None,
                 reference_video_urls=""):
        _require_deps()
        img_refs = (_upload_image_input(images_batch, 10)
                    if images_batch is not None else [])
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(img_refs) < 10:
                img_refs += _upload_image_input(r, 10 - len(img_refs))
        img_refs += _resolve_media_list(reference_urls, 10 - len(img_refs))
        vid_refs = []
        if reference_video_1 is not None:
            vurl, _, _, _, _ = _upload_video_input_ex(
                reference_video_1, label="видео-референс", min_duration=0.0)
            vid_refs.append(vurl)
        vid_refs += _resolve_media_list(reference_video_urls, 3 - len(vid_refs))

        args = {"prompt": prompt, "resolution": resolution,
                "aspect_ratio": aspect_ratio, "duration": int(duration)}
        if img_refs or vid_refs:
            args["image_urls"] = img_refs
            if vid_refs:
                args["reference_video_urls"] = vid_refs
            endpoint = "google/gemini-omni-flash/v1.2/reference-to-video"
        elif image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                if duration > 10:
                    raise RuntimeError(
                        "Gemini Omni: с end_image длительность не больше 10 с — "
                        f"сейчас {duration}.")
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            endpoint = "google/gemini-omni-flash/v1.2/image-to-video"
        else:
            if end_image is not None:
                raise RuntimeError(
                    "Gemini Omni: end_image работает только вместе с image.")
            endpoint = "google/gemini-omni-flash/v1.2/text-to-video"
        rate = _OMNI_RATE.get(resolution, 0.0819)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${rate * duration:.2f} "
              f"({duration} с, {resolution})")
        result = _run_request(endpoint, args, est_seconds=duration * 12 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "gemini_omni")


# ---------------------------------------------------------------------------
# FLUX 3 Max (Black Forest Labs) — видео: t2v, i2v, keyframes
# ---------------------------------------------------------------------------

FLUX3MAX_DURATIONS = [str(i) for i in range(5, 21)]
FLUX3MAX_RES = ["720p", "1080p", "2K", "4K"]
_FLUX3MAX_RATE = {"720p": 0.17, "1080p": 0.29, "2K": 0.40, "4K": 0.80}
FLUX3MAX_ASPECTS = ["auto", "21:9", "2:1", "16:9", "4:3", "1:1", "3:4", "9:16"]


class Flux3MaxVideo:
    """FLUX 3 Max (Black Forest Labs) — видео 5–20 с, 720p/1080p/2K/4K, звук.
    Режим по входам: без медиа — text-to-video; с image — image-to-video
    (+end_image как последний кадр); с keyframes — ролик между ключевыми
    кадрами (до 10 картинок, у каждой свой номер кадра при 24 fps).

    reasoning_level: high — модель дольше думает над промптом (по умолчанию),
    low — быстрее и дешевле по времени. Цена $0.17/0.29/0.40/0.80 за секунду
    (720p/1080p/2K/4K).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "duration": (FLUX3MAX_DURATIONS, {"default": "5"}),
                "resolution": (FLUX3MAX_RES, {"default": "720p"}),
                "aspect_ratio": (FLUX3MAX_ASPECTS, {"default": "auto"}),
                "reasoning_level": (["high", "low"], {"default": "high"}),
                "generate_audio": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "end_image": ("IMAGE", {"tooltip": "последний кадр; нужен image"}),
                "keyframes": ("IMAGE", {"tooltip":
                                        "батч ключевых кадров; позиции задаются keyframe_positions"}),
                "keyframe_positions": ("STRING", {
                    "default": "",
                    "tooltip": "номера кадров при 24 fps через запятую (0, 48, 96). "
                               "Пусто — равномерно по всему ролику"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/FLUX"

    def generate(self, prompt, duration="5", resolution="720p", aspect_ratio="auto",
                 reasoning_level="high", generate_audio=True, image=None,
                 end_image=None, keyframes=None, keyframe_positions="", seed=-1):
        _require_deps()
        if not prompt.strip():
            raise RuntimeError("FLUX 3 Max: нужен prompt.")
        secs = int(duration)
        args = {"prompt": prompt, "duration": secs, "resolution": resolution,
                "aspect_ratio": aspect_ratio, "reasoning_level": reasoning_level,
                "generate_audio": bool(generate_audio)}
        _seed_arg(args, seed)
        if keyframes is not None:
            urls = _upload_image_input(keyframes, 10)
            if not urls:
                raise RuntimeError("FLUX 3 Max: пустой батч keyframes.")
            total = secs * 24
            if keyframe_positions.strip():
                try:
                    pos = [int(float(x)) for x in
                           keyframe_positions.replace(";", ",").split(",") if x.strip()]
                except ValueError as e:
                    raise RuntimeError(
                        f"keyframe_positions: нужны числа через запятую ({e}).") from e
            else:
                n = len(urls)
                pos = [round(i * (total - 1) / max(1, n - 1)) for i in range(n)] if n > 1 else [0]
            if len(pos) != len(urls):
                raise RuntimeError(
                    f"FLUX 3 Max: кадров {len(urls)}, а позиций {len(pos)} — "
                    f"числа должны совпадать.")
            args["keyframes"] = [{"image_url": u, "frame_index": int(p)}
                                 for u, p in zip(urls, pos)]
            print(f"[fal flux-3-max] ключевые кадры: {len(urls)} (позиции {pos})")
            endpoint = "blackforestlabs/flux-3-max/keyframes-to-video"
        elif image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            if end_image is not None:
                args["end_image_url"] = _upload_image_input(end_image, 1)[0]
            endpoint = "blackforestlabs/flux-3-max/image-to-video"
        else:
            if end_image is not None:
                raise RuntimeError("FLUX 3 Max: end_image работает только вместе с image.")
            endpoint = "blackforestlabs/flux-3-max/text-to-video"
        rate = _FLUX3MAX_RATE.get(resolution, 0.17)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${rate * secs:.2f} "
              f"({secs} с, {resolution})")
        result = _run_request(endpoint, args, est_seconds=secs * 20 + 120) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        return _finish(video["url"], "flux3max")


# ---------------------------------------------------------------------------
# Kling o3 (Kuaishou) — image-to-video, уровни standard и pro
# ---------------------------------------------------------------------------

KLING_O3_DURATIONS = [str(i) for i in range(3, 16)]
_KLING_O3_RATE = {"standard": (0.084, 0.112), "pro": (0.112, 0.168)}


class KlingO3Video:
    """Kling o3 (Kuaishou) — image-to-video с первым кадром и необязательным
    последним. 3–15 с, уровень standard (дешевле) или pro (качественнее),
    нативное аудио опционально (удорожает).

    shot_type = intelligent — модель сама решает, где поставить монтажные
    склейки; customize — склейки по multi_prompt (JSON-массив сцен, как у
    Kling 4.0). Цена за секунду: standard $0.084 / $0.112 со звуком,
    pro $0.112 / $0.168.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "первый кадр"}),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "pro"], {"default": "standard"}),
                "duration": (KLING_O3_DURATIONS, {"default": "5"}),
                "generate_audio": ("BOOLEAN", {"default": False}),
            },
            "optional": {
                "end_image": ("IMAGE",),
                "shot_type": (["customize", "intelligent"], {"default": "customize"}),
                "multi_prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                            'JSON-массив сцен: [{"prompt": "...", "duration": 5}, ...]'}),
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "cfg_scale": ("FLOAT", {"default": 0.5, "min": 0.0, "max": 1.0,
                                        "step": 0.05}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Kling"

    def generate(self, image, prompt, tier="standard", duration="5",
                 generate_audio=False, end_image=None, shot_type="customize",
                 multi_prompt="", negative_prompt="", cfg_scale=0.5):
        _require_deps()
        shots, shot_secs = _kling4_multi_prompt(multi_prompt)
        args = {"image_url": _upload_image_input(image, 1)[0],
                "duration": duration, "cfg_scale": float(cfg_scale),
                "generate_audio": bool(generate_audio)}
        if end_image is not None:
            args["end_image_url"] = _upload_image_input(end_image, 1)[0]
        if shots:
            args["multi_prompt"] = shots
            args["shot_type"] = shot_type
            secs = shot_secs
        else:
            if prompt.strip():
                args["prompt"] = prompt
            elif not prompt.strip():
                raise RuntimeError(
                    "Kling o3: нужен prompt или multi_prompt.")
            secs = int(duration)
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt
        endpoint = f"fal-ai/kling-video/o3/{tier}/image-to-video"
        off, on = _KLING_O3_RATE.get(tier, (0.084, 0.112))
        per = on if generate_audio else off
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per * secs:.2f} "
              f"({secs} с, {tier}, звук {'вкл' if generate_audio else 'выкл'})")
        result = _run_request(endpoint, args, est_seconds=secs * 30 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "kling_o3")


# ---------------------------------------------------------------------------
# PixVerse V6 Max — t2v и i2v, 360p–1080p
# ---------------------------------------------------------------------------

PIXVERSE_RES = ["720p", "1080p", "540p", "360p"]
PIXVERSE_STYLES = ["none", "anime", "3d_animation", "clay", "comic", "cyberpunk"]
_PIXVERSE_RATE = {"360p": (0.054, 0.081), "540p": (0.081, 0.099),
                  "720p": (0.099, 0.135), "1080p": (0.198, 0.252)}


class PixVerseV6Video:
    """PixVerse V6 Max — видео 1–15 с, 360p–1080p. Без картинки —
    text-to-video, с image — image-to-video (первый кадр).

    style задаёт готовый визуальный стиль (anime, clay, comic, cyberpunk,
    3d_animation); thinking_type управляет оптимизацией промпта (auto —
    решает модель); multi-clip добавляет динамичные смены камеры без
    наценки. Цена за секунду: 360p $0.054, 540p $0.081, 720p $0.099,
    1080p $0.198 (со звуком дороже).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "duration": ("INT", {"default": 5, "min": 1, "max": 15}),
                "resolution": (PIXVERSE_RES, {"default": "720p"}),
                "aspect_ratio": (["16:9", "9:16", "1:1", "4:3", "3:4", "3:2",
                                  "2:3", "21:9"], {"default": "16:9"}),
                "style": (PIXVERSE_STYLES, {"default": "none"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "первый кадр (image-to-video)"}),
                "generate_audio_switch": ("BOOLEAN", {"default": False, "tooltip":
                                                      "музыка, звуки и речь моделью"}),
                "generate_multi_clip_switch": ("BOOLEAN", {"default": False}),
                "thinking_type": (["auto", "enabled", "disabled"], {"default": "auto"}),
                "negative_prompt": ("STRING", {"multiline": True, "default": ""}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/PixVerse"

    def generate(self, prompt, duration=5, resolution="720p", aspect_ratio="16:9",
                 style="none", image=None, generate_audio_switch=False,
                 generate_multi_clip_switch=False, thinking_type="auto",
                 negative_prompt="", seed=-1):
        _require_deps()
        args = {"prompt": prompt[:2048], "duration": int(duration),
                "resolution": resolution, "thinking_type": thinking_type}
        if style and style != "none":
            args["style"] = style
        if generate_audio_switch:
            args["generate_audio_switch"] = True
        if generate_multi_clip_switch:
            args["generate_multi_clip_switch"] = True
        if negative_prompt.strip():
            args["negative_prompt"] = negative_prompt[:2048]
        _seed_arg(args, seed)
        if image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            endpoint = "pixverse/v6/max/image-to-video"
        else:
            args["aspect_ratio"] = aspect_ratio
            endpoint = "pixverse/v6/max/text-to-video"
        off, on = _PIXVERSE_RATE.get(resolution, (0.099, 0.135))
        per = on if generate_audio_switch else off
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per * duration:.2f} "
              f"({duration} с, {resolution}, звук "
              f"{'вкл' if generate_audio_switch else 'выкл'})")
        result = _run_request(endpoint, args, est_seconds=duration * 15 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "pixverse")



# ---------------------------------------------------------------------------
# FLUX 3.1 Video (Black Forest Labs) — t2v, i2v и reference, 5–20 с, до 4K
# ---------------------------------------------------------------------------

FLUX31V_DURATIONS = ["auto"] + [str(i) for i in range(5, 21)]
FLUX31V_RES = ["720p", "1080p", "1440p", "2160p"]
FLUX31V_ASPECTS = ["auto", "21:9", "2:1", "16:9", "4:3", "1:1", "3:4", "9:16", "9:21"]
# $ за секунду: tier -> режим -> разрешение
_FLUX31V_RATE = {
    "standard": {"plain": {"720p": 0.12, "1080p": 0.22, "1440p": 0.28, "2160p": 0.41},
                 "reference": {"720p": 0.13, "1080p": 0.23, "1440p": 0.30, "2160p": 0.44}},
    "fast": {"plain": {"720p": 0.10, "1080p": 0.20, "1440p": 0.26, "2160p": 0.39},
             "reference": {"720p": 0.11, "1080p": 0.21, "1440p": 0.28, "2160p": 0.42}},
}


class Flux31Video:
    """FLUX 3.1 Video (Black Forest Labs) через fal — видео 5–20 с (или auto),
    720p/1080p/1440p/4K. Режим выбирается по входам:

    • без медиа — text-to-video;
    • image — image-to-video (кадр-открывашка);
    • референсы — reference-to-video: до 8 медиа суммарно (картинки, видео,
      аудио; у видео берутся первые 20 с, у аудио — первые 20 из 60).
      В промпте ссылки: image 1, video 1, audio 1.

    tier = fast — быстрый уровень, примерно на 2 цента за секунду дешевле.
    safety_tolerance: 0 — строже всего, 4 — мягче. duration = auto — модель
    сама выберет длину по промпту и референсам.

    Цена за секунду (standard): $0.12/0.22/0.28/0.41 для t2v и i2v,
    $0.13/0.23/0.30/0.44 для reference; fast: $0.10–0.42.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (["standard", "fast"], {"default": "standard", "tooltip":
                                                "fast дешевле и быстрее"}),
                "resolution": (FLUX31V_RES, {"default": "720p"}),
                "aspect_ratio": (FLUX31V_ASPECTS, {"default": "auto"}),
                "duration": (FLUX31V_DURATIONS, {"default": "auto", "tooltip":
                                                 "auto — модель выберет сама"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "кадр-открывашка (image-to-video)"}),
                "images_batch": ("IMAGE", {"tooltip":
                                           "батч референсов (reference): каждый кадр — отдельный референс"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_video_1": ("VIDEO", {"tooltip":
                                                "видео-референс: с motion и стилем; первые 20 с"}),
                "reference_video_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_audio_1": ("AUDIO", {"tooltip":
                                                "аудио-референс, первые 20 с"}),
                "reference_audio_urls": ("STRING", {"multiline": True, "default": ""}),
                "safety_tolerance": ("INT", {"default": 2, "min": 0, "max": 4}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/FLUX"

    def generate(self, prompt, tier="standard", resolution="720p",
                 aspect_ratio="auto", duration="auto", image=None,
                 images_batch=None, reference_1=None, reference_2=None,
                 reference_3=None, reference_4=None, reference_urls="",
                 reference_video_1=None, reference_video_urls="",
                 reference_audio_1=None, reference_audio_urls="",
                 safety_tolerance=2):
        _require_deps()
        if not prompt.strip():
            raise RuntimeError("FLUX 3.1 Video: нужен prompt.")
        if images_batch is not None and len(images_batch) > 8:
            print(f"[fal flux-3.1-video] ВНИМАНИЕ: кадров в батче "
                  f"{len(images_batch)}, лимит референсов 8 — лишние НЕ отправлены")
        img_refs = (_upload_image_input(images_batch, 8)
                    if images_batch is not None else [])
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(img_refs) < 8:
                img_refs += _upload_image_input(r, 8 - len(img_refs))
        img_refs += _resolve_media_list(reference_urls, 8 - len(img_refs))

        vid_refs = []
        if reference_video_1 is not None:
            vurl, _, _, _, _ = _upload_video_input_ex(
                reference_video_1, label="видео-референс", min_duration=0.0)
            vid_refs.append(vurl)
        vid_refs += _resolve_media_list(reference_video_urls, 8 - len(vid_refs))

        aud_refs = []
        if reference_audio_1 is not None:
            aud_refs.append(_upload_audio_input(reference_audio_1))
        aud_refs += _resolve_media_list(reference_audio_urls, 8 - len(aud_refs))

        total_refs = len(img_refs) + len(vid_refs) + len(aud_refs)
        if total_refs > 8:
            raise RuntimeError(
                f"FLUX 3.1 Video: референсов {total_refs} — суммарно по картинкам, "
                f"видео и аудио допустимо максимум 8.")

        args = {"prompt": prompt, "resolution": resolution,
                "aspect_ratio": aspect_ratio,
                "safety_tolerance": int(safety_tolerance)}
        if duration != "auto":
            args["duration"] = int(duration)

        if total_refs:
            if img_refs:
                args["image_urls"] = img_refs
            if vid_refs:
                args["video_urls"] = vid_refs
            if aud_refs:
                args["audio_urls"] = aud_refs
            endpoint = (f"blackforestlabs/flux-3.1/"
                        f"{'fast/' if tier == 'fast' else ''}reference-to-video")
            mode = "reference"
            print(f"[fal flux-3.1-video] референсы: {len(img_refs)} картинок / "
                  f"{len(vid_refs)} видео / {len(aud_refs)} аудио")
        elif image is not None:
            args["image_url"] = _upload_image_input(image, 1)[0]
            endpoint = (f"blackforestlabs/flux-3.1/"
                        f"{'fast/' if tier == 'fast' else ''}image-to-video")
            mode = "plain"
        else:
            endpoint = (f"blackforestlabs/flux-3.1/"
                        f"{'fast/' if tier == 'fast' else ''}text-to-video")
            mode = "plain"

        secs = int(duration) if duration != "auto" else 8
        rate = _FLUX31V_RATE.get(tier, _FLUX31V_RATE["standard"])[mode].get(
            resolution, 0.12)
        tail = " (auto: оценка по 8 с)" if duration == "auto" else ""
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${rate * secs:.2f} "
              f"({secs} с, {resolution}, {tier}{tail})")
        result = _run_request(endpoint, args, est_seconds=secs * 15 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        return _finish(video["url"], "flux31_video")



# ---------------------------------------------------------------------------
# Nano Banana 3 — утилиты: апскейл, сегментация, слои, восприятие
# ---------------------------------------------------------------------------

NB3_RES_UTIL = ["2K", "4K", "8K"]
_NB3_EST = {"1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002}


class NanoBanana3Upsample:
    """Nano Banana 3 Upsample — увеличение 1–14 картинок сразу до 2K / 4K / 8K
    с сохранением композиции и пропорций. Один запрос на батч: кадры идут
    референсами к одной генерации. 8K требует крупного источника.

    Цена токенная, ориентир fal: ≈$0.059 (2K), $0.133 (4K), $0.400 (8K) за
    картинку. Реальные токены печатаются в консоль.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images_batch": ("IMAGE", {"tooltip": "1–14 кадров: каждый станет отдельным апскейлом"}),
                "resolution": (NB3_RES_UTIL, {"default": "2K"}),
            },
            "optional": {
                "output_format": (["png", "jpeg", "webp"], {"default": "png"}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "run"
    CATEGORY = "fal/Nano Banana"

    def run(self, images_batch, resolution="2K", output_format="png",
            safety_tolerance="4"):
        _require_deps()
        urls = _upload_image_input(images_batch, 14)
        if not urls:
            raise RuntimeError("Nano Banana 3 Upsample: пустой IMAGE-вход.")
        args = {"image_urls": urls, "resolution": resolution,
                "output_format": output_format, "safety_tolerance": safety_tolerance}
        est = _NB3_EST.get(resolution, 0.0593) * len(urls)
        print(f"[fal google/nano-banana-3/upsample] {len(urls)} картинок, "
              f"{resolution}, ориентировочно ~${est:.3f}")
        result = _run_request("google/nano-banana-3/upsample", args,
                              est_seconds=40 * len(urls)) or {}
        out = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not out:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        return _download_images_as_tensor(out), "\n".join(out)


class NanoBanana3Segment:
    """Nano Banana 3 Segment — вырезание объектов на прозрачный RGBA. Объекты
    задаются списком (по строке на объект) или свободным промптом; marked_image
    — копия исходника с пометками (рамки, круги), помогает модели.

    placement = original сохраняет координаты холста (для композитинга),
    centered — объект по центру. Выходы: images и alpha (1 = прозрачно).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "resolution": (NB3_RES_UTIL, {"default": "2K"}),
                "thinking_level": (["medium", "high", "minimal"], {"default": "medium"}),
            },
            "optional": {
                "objects": ("STRING", {"multiline": True, "default": "", "tooltip":
                                       "что вырезать: по объекту на строку (например «cat», «red cup»)"}),
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "свободная инструкция, если objects пуст"}),
                "marked_image": ("IMAGE", {"tooltip":
                                           "исходник с пометками (рамки/круги) — помогает выделить объект"}),
                "placement": (["original", "centered"], {"default": "original"}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls", "description")
    FUNCTION = "run"
    CATEGORY = "fal/Nano Banana"

    def run(self, image, resolution="2K", thinking_level="medium", objects="",
            prompt="", marked_image=None, placement="original",
            safety_tolerance="4"):
        _require_deps()
        objs = [o.strip() for o in (objects or "").splitlines() if o.strip()]
        if not objs and not prompt.strip():
            raise RuntimeError(
                "Nano Banana 3 Segment: укажи objects (по объекту на строку) или prompt.")
        args = {"image_url": _upload_image_input(image, 1)[0],
                "resolution": resolution, "thinking_level": thinking_level,
                "placement": placement, "safety_tolerance": safety_tolerance}
        if objs:
            args["objects"] = objs
        if prompt.strip():
            args["prompt"] = prompt
        if marked_image is not None:
            args["marked_image_url"] = _upload_image_input(marked_image, 1)[0]
        print(f"[fal google/nano-banana-3/segment] объектов: {len(objs) or 'промпт'}, "
              f"{resolution}, ориентировочно ~${_NB3_EST.get(resolution, 0.0593):.3f}")
        result = _run_request("google/nano-banana-3/segment", args, est_seconds=60) or {}
        urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        images, alpha = _download_images_rgba(urls)
        return images, alpha, "\n".join(urls), result.get("description") or ""


class NanoBanana3Layers:
    """Nano Banana 3 — слои двумя способами:

    • decompose — раскладывает картинку на 3–6 полноразмерных PNG-слоёв
      (0 — дорисованный фон, далее прозрачные объекты); можно описать слои
      списком, по строке на слой;
    • svg — генерирует редактируемый многослойный SVG по промпту (до 14
      картинок-референсов); выходы — превью (IMAGE) и сам SVG-текст (STRING).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "mode": (["decompose", "svg"], {"default": "decompose"}),
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "decompose — что отделить; svg — что нарисовать"}),
                "resolution": (NB3_RES_UTIL, {"default": "2K"}),
                "thinking_level": (["high", "medium", "minimal"], {"default": "high"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "источник для decompose"}),
                "num_layers": ("INT", {"default": 4, "min": 3, "max": 6}),
                "layer_descriptions": ("STRING", {"multiline": True, "default": "",
                                                  "tooltip": "описания слоёв, по строке; пусто — авто"}),
                "reference_images": ("IMAGE", {"tooltip":
                                               "батч референсов для svg (до 14)"}),
                "system_prompt": ("STRING", {"multiline": True, "default": ""}),
                "aspect_ratio": (NB3_ASPECTS, {"default": "auto"}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "svg", "description")
    FUNCTION = "run"
    CATEGORY = "fal/Nano Banana"

    def run(self, mode="decompose", prompt="", resolution="2K",
            thinking_level="high", image=None, num_layers=4,
            layer_descriptions="", reference_images=None, system_prompt="",
            aspect_ratio="auto", safety_tolerance="4", seed=-1):
        _require_deps()
        est = _NB3_EST.get(resolution, 0.0593)
        print(f"[fal google/nano-banana-3/{'layer-decomposition' if mode == 'decompose' else 'svg-layering'}]"
              f" {resolution}, ориентировочно ~${est:.3f}")
        if mode == "decompose":
            if image is None:
                raise RuntimeError("Nano Banana 3 Layers: для decompose нужен image.")
            args = {"image_url": _upload_image_input(image, 1)[0],
                    "num_layers": int(num_layers), "resolution": resolution,
                    "thinking_level": thinking_level,
                    "safety_tolerance": safety_tolerance}
            if prompt.strip():
                args["prompt"] = prompt
            descs = [d.strip() for d in (layer_descriptions or "").splitlines() if d.strip()]
            if descs:
                if not (3 <= len(descs) <= 6):
                    raise RuntimeError(
                        f"Нужно от 3 до 6 описаний слоёв, а их {len(descs)}.")
                args["layers"] = descs
            _seed_arg(args, seed)
            result = _run_request("google/nano-banana-3/layer-decomposition", args,
                                  est_seconds=90) or {}
            urls = [i["url"] for i in result.get("layers", []) if i.get("url")]
            if not urls:
                raise RuntimeError(f"fal не вернул слои: {result}")
            print(f"[fal] слоёв: {len(urls)}")
            return (_download_images_as_tensor(urls), "\n".join(urls), "",
                    result.get("description") or "")

        if not prompt.strip():
            raise RuntimeError("Nano Banana 3 Layers: для svg нужен prompt.")
        args = {"prompt": prompt, "resolution": resolution,
                "thinking_level": thinking_level, "aspect_ratio": aspect_ratio,
                "safety_tolerance": safety_tolerance}
        if reference_images is not None:
            refs = _upload_image_input(reference_images, 14)
            if refs:
                args["image_urls"] = refs
                print(f"[fal] референсов для svg: {len(refs)}")
        if system_prompt.strip():
            args["system_prompt"] = system_prompt
        _seed_arg(args, seed)
        result = _run_request("google/nano-banana-3/svg-layering", args,
                              est_seconds=90) or {}
        prev = (result.get("preview_image") or {}).get("url")
        svg_url = (result.get("svg") or {}).get("url")
        svg_text = ""
        if svg_url:
            try:
                svg_text = _download_bytes(svg_url).decode("utf-8", "ignore")
            except Exception as e:
                print(f"[fal svg-layering] SVG не скачался ({type(e).__name__}): {svg_url}")
                svg_text = svg_url
        if not prev:
            raise RuntimeError(f"fal не вернул превью: {result}")
        return (_download_images_as_tensor([prev]), prev, svg_text,
                result.get("description") or "")


class NanoBanana3Perception:
    """Nano Banana 3 Dense Perception — плотное восприятие кадра пиксель-в-
    пиксель: карта сегментации (плоские цветные маски), метрическая глубина
    или нормали поверхности. target уточняет объект для instance_segmentation
    (например «car», «corn kernel»).

    thinking_level = high рекомендован для сложных сцен; выход — PNG-карта.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "task": (["instance_segmentation", "metric_depth", "surface_normals"],
                         {"default": "instance_segmentation"}),
                "resolution": (["2K", "1K", "4K", "8K"], {"default": "2K"}),
                "thinking_level": (["high", "medium", "minimal"], {"default": "high"}),
            },
            "optional": {
                "target": ("STRING", {"default": "", "tooltip":
                                      "класс объекта для instance_segmentation"}),
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "уточнение трактовки (например «стекло считать непрозрачным»)"}),
                "aspect_ratio": (NB3_ASPECTS, {"default": "auto"}),
                "safety_tolerance": (["4", "1", "2", "3", "5", "6"], {"default": "4"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("image", "image_url", "description")
    FUNCTION = "run"
    CATEGORY = "fal/Nano Banana"

    def run(self, image, task="instance_segmentation", resolution="2K",
            thinking_level="high", target="", prompt="", aspect_ratio="auto",
            safety_tolerance="4", seed=-1):
        _require_deps()
        args = {"image_url": _upload_image_input(image, 1)[0], "task": task,
                "resolution": resolution, "thinking_level": thinking_level,
                "aspect_ratio": aspect_ratio, "safety_tolerance": safety_tolerance}
        if target.strip():
            args["target"] = target.strip()
        if prompt.strip():
            args["prompt"] = prompt
        _seed_arg(args, seed)
        print(f"[fal google/nano-banana-3/dense-perception] {task}, {resolution}, "
              f"ориентировочно ~${_NB3_EST.get(resolution, 0.0593):.3f}")
        result = _run_request("google/nano-banana-3/dense-perception", args,
                              est_seconds=90) or {}
        url = (result.get("image") or {}).get("url")
        if not url:
            raise RuntimeError(f"fal не вернул карту: {result}")
        return _download_single_image(url), url, result.get("description") or ""


# ---------------------------------------------------------------------------
# Seedream 5.5 Layerize (ByteDance) — разложение на слои
# ---------------------------------------------------------------------------

class SeedreamV55Layerize:
    """Seedream 5.5 Layerize — раскладывает картинку на базовый слой и до 99
    отдельных редактируемых слоёв (PNG). prompt направляет, что отделять;
    enable_text_recognition добавляет OCR-текст форматированных слоёв (выход
    text_recognition).

    Оплата за каждый возвращённый кадр ($0.03 при 1K/1.5K, $0.0405 при 2K)
    плюс $0.012 за входной кадр. max_images ограничивает число слоёв.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "image_size": (["auto", "auto_1K", "auto_1.5K", "auto_2K"],
                               {"default": "auto"}),
                "max_images": ("INT", {"default": 30, "min": 2, "max": 100}),
            },
            "optional": {
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "что отделить; пусто — модель решает сама"}),
                "output_format": (["png", "jpeg"], {"default": "png", "tooltip":
                                                    "база; слои всегда PNG"}),
                "enable_text_recognition": ("BOOLEAN", {"default": False}),
                "watermark": ("BOOLEAN", {"default": False}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "image_urls")
    FUNCTION = "run"
    CATEGORY = "fal/Seedream"

    def run(self, image, image_size="auto", max_images=30, prompt="",
            output_format="png", enable_text_recognition=False, watermark=False):
        _require_deps()
        args = {"image_url": _upload_image_input(image, 1)[0],
                "image_size": image_size, "max_images": int(max_images),
                "output_format": output_format,
                "enable_text_recognition": bool(enable_text_recognition)}
        if prompt.strip():
            args["prompt"] = prompt
        if watermark:
            args["watermark"] = True
        big = image_size == "auto_2K"
        per = 0.0405 if big else 0.03
        est = per * min(int(max_images), 6) + 0.012
        print(f"[fal bytedance/seedream/v5.5/layerize] до {max_images} слоёв, "
              f"{image_size}, ориентировочно ~${est:.3f} (плата за каждый слой)")
        result = _run_request("bytedance/seedream/v5.5/layerize", args,
                              est_seconds=120) or {}
        urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not urls:
            urls = [(l.get("image") or {}).get("url") or l.get("url")
                    for l in result.get("layers", [])]
            urls = [u for u in urls if u]
        if not urls:
            raise RuntimeError(f"fal не вернул слои: {result}")
        print(f"[fal] получено слоёв: {len(urls)} (≈${per * len(urls) + 0.012:.3f})")
        return _download_images_as_tensor(urls), "\n".join(urls)


# ---------------------------------------------------------------------------
# Ideogram 4.5 — t2i и edit
# ---------------------------------------------------------------------------

_IDEO45_PRICE = {"very_low": (None, 0.008), "low": (0.03, 0.03),
                 "medium": (0.06, 0.06), "high": (0.10, 0.22)}


class Ideogram45:
    """Ideogram 4.5 через fal — генерация и правка. Качество: low $0.03,
    medium $0.06, high $0.10 за картинку (в edit very_low — $0.008, high —
    $0.22). Размер на цену не влияет.

    Без картинки — text-to-image (quality низкое/среднее/высокое), с image —
    edit: источник + до 4 референсов (с маской — до 3), маска чёрным
    отмечает правку (нода инвертирует маску ComfyUI сама). magic_prompt —
    Ideogram-режим дораскрытия промпта (auto/on/off), перекрывает
    enable_prompt_expansion. Прозрачный фон — png.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "quality": (["medium", "high", "low"], {"default": "medium"}),
                "num_images": ("INT", {"default": 1, "min": 1, "max": 8}),
                "image_size": (["auto", "square_hd", "square", "portrait_4_3",
                                "portrait_16_9", "landscape_4_3", "landscape_16_9"],
                               {"default": "square_hd"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "источник для edit"}),
                "mask": ("MASK", {"tooltip": "белое = зона правки (инвертируется под fal)"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "edit_precision": (["regular", "high"], {"default": "regular"}),
                "context_window": (["none", "auto"], {"default": "none"}),
                "background": (["auto", "transparent", "opaque"], {"default": "auto"}),
                "magic_prompt": (["auto", "on", "off"], {"default": "auto", "tooltip":
                                                         "перекрывает enable_prompt_expansion"}),
                "enable_password": ("BOOLEAN", {"default": False}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "alpha", "image_urls")
    FUNCTION = "generate"
    CATEGORY = "fal/Ideogram"

    def generate(self, prompt, quality="medium", num_images=1,
                 image_size="square_hd", image=None, mask=None, reference_1=None,
                 reference_2=None, reference_3=None, reference_4=None,
                 reference_urls="", edit_precision="regular", context_window="none",
                 background="auto", magic_prompt="auto", enable_password=False,
                 seed=-1):
        _require_deps()
        est_key = quality
        if image is not None and quality == "very_low":
            est_key = "very_low"
        args = {"prompt": prompt, "quality": quality, "num_images": num_images}
        if magic_prompt != "auto":
            args["magic_prompt"] = magic_prompt
        _seed_arg(args, seed)
        if image is None:
            if mask is not None or any(r is not None for r in
                                       (reference_1, reference_2, reference_3,
                                        reference_4)) or reference_urls.strip():
                raise RuntimeError(
                    "Ideogram 4.5: маска/референсы только с источником — подключи image.")
            if quality == "very_low":
                raise RuntimeError(
                    "Ideogram 4.5: very_low есть только у edit.")
            args["image_size"] = image_size
            if background != "auto":
                args["background"] = background
            endpoint = "ideogram/v4.5"
            editing = False
        else:
            refs = []
            for r in (reference_1, reference_2, reference_3, reference_4):
                if r is not None and len(refs) < 4:
                    refs += _upload_image_input(r, 4 - len(refs))
            refs += _resolve_media_list(reference_urls, 4 - len(refs))
            max_refs = 3 if mask is not None else 4
            if len(refs) > max_refs:
                raise RuntimeError(
                    f"Ideogram 4.5 edit: референсов {len(refs)} — максимум {max_refs}"
                    + (" с маской" if mask is not None else "") + ".")
            args["image_url"] = _upload_image_input(image, 1)[0]
            if refs:
                args["reference_image_urls"] = refs
            if mask is not None:
                args["mask_url"] = _ideogram46_mask_url(mask)
            if edit_precision == "high":
                args["edit_precision"] = "high"
                if context_window != "none":
                    args["context_window"] = context_window
            if mask is None and edit_precision == "regular":
                if image_size != "auto":
                    args["image_size"] = image_size
                if background != "auto":
                    args["background"] = background
            endpoint = "ideogram/v4.5/edit"
            editing = True
        if enable_password:
            print("[fal ideogram-4.5] enable_password не документирован в схеме — "
                  "поле не отправляю")
        t2i_per, edit_per = _IDEO45_PRICE.get(est_key, (0.06, 0.06))
        per = edit_per if editing else (t2i_per or 0.06)
        print(f"[fal {endpoint}] ориентировочная стоимость: ~${per * num_images:.3f} "
              f"({num_images} шт, {quality})")
        result = _run_request(endpoint, args, est_seconds=20 * num_images) or {}
        urls = [i["url"] for i in result.get("images", []) if i.get("url")]
        if not urls:
            raise RuntimeError(f"fal не вернул изображения: {result}")
        if result.get("seed") is not None:
            print(f"[fal] seed: {result['seed']}")
        images, alpha = _download_images_rgba(urls)
        return images, alpha, "\n".join(urls)



# ---------------------------------------------------------------------------
# Видео из картинки и аудио: OmniHuman v2, H3 Max Lip Sync,
# Vidu Q4 Reference, HeyGen Video Reference
# ---------------------------------------------------------------------------

def _audio_seconds(audio):
    """Длительность AUDIO-входа ComfyUI в секундах (для оценки цены)."""
    try:
        wf = audio["waveform"]
        sr = int(audio["sample_rate"])
        samples = int(wf.shape[-1]) if hasattr(wf, "shape") else int(len(wf[0]))
        return samples / float(sr)
    except Exception:
        return 0.0


class OmniHumanV2:
    """OmniHuman v2 (ByteDance) — оживляет человека на фото под аудиодорожку:
    мимика, эмоции и жесты следуют за речью. prompt необязателен и управляет
    сценой, движением и камерой (китайский, английский, японский, корейский,
    испанский, индонезийский).

    Длительность ролика равна длине аудио, поэтому цена считается по ней:
    $0.105 за секунду. Картинка — до 30 МБ, отношение сторон 0.4–2.5.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "человек на кадре; пропорции 0.4–2.5"}),
                "audio": ("AUDIO", {"tooltip": "речь или песня: под неё движется мимика"}),
            },
            "optional": {
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "сцена, движение и камера (необязательно)"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("FLOAT",)
    RETURN_NAMES = RETURN_NAMES + ("duration",)
    FUNCTION = "generate"
    CATEGORY = "fal/ByteDance"

    def generate(self, image, audio, prompt=""):
        _require_deps()
        secs = _audio_seconds(audio)
        args = {"image_url": _upload_image_input(image, 1)[0],
                "audio_url": _upload_audio_input(audio)}
        if prompt.strip():
            args["prompt"] = prompt
        print(f"[fal bytedance/omnihuman/v2] аудио {secs:.1f} с, "
              f"ориентировочная стоимость: ~${0.105 * secs:.2f}")
        result = _run_request("bytedance/omnihuman/v2", args,
                              est_seconds=int(secs * 20) + 120) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        return _finish(video["url"], "omnihuman") + (float(result.get("duration") or secs),)


class MinimaxH3MaxLipSync:
    """MiniMax H3 Max Lip Sync — синхронизация губ по аудио: берёт картинку и
    дорожку не короче 5 секунд, ведёт мимику под речь. enable_transcription
    расшифровывает аудио и использует текст как подсказку (выключи, если
    дорожка без речи).

    Разрешение 480P/768P/1080P/2K; пропорции берутся ближайшие к картинке.
    Цена $0.05/0.08/0.16 за секунду (480P/768P/1080P) плюс токены за
    референсы сверх включённых 4096.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "лицо/человек; пропорции 0.4–2.5"}),
                "audio": ("AUDIO", {"tooltip": "дорожка не короче 5 с"}),
                "resolution": (["768P", "1080P", "480P", "2K"], {"default": "768P"}),
            },
            "optional": {
                "enable_transcription": ("BOOLEAN", {"default": True, "tooltip":
                                                     "расшифровать аудио и использовать текст"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("FLOAT", "INT")
    RETURN_NAMES = RETURN_NAMES + ("duration", "seed")
    FUNCTION = "generate"
    CATEGORY = "fal/MiniMax"

    def generate(self, image, audio, resolution="768P",
                 enable_transcription=True, seed=-1):
        _require_deps()
        secs = _audio_seconds(audio)
        if secs and secs < 5:
            raise RuntimeError(
                f"H3 Max Lip Sync: аудио {secs:.1f} с — нужно не короче 5 с.")
        args = {"image_url": _upload_image_input(image, 1)[0],
                "audio_url": _upload_audio_input(audio),
                "resolution": resolution,
                "enable_transcription": bool(enable_transcription)}
        _seed_arg(args, seed)
        rate = {"480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.16}.get(
            resolution, 0.08)
        print(f"[fal minimax/h3-max/lip-sync/image-to-video] {resolution}, "
              f"аудио {secs:.1f} с, ориентировочно ~${rate * secs:.2f} + токены")
        result = _run_request("minimax/h3-max/lip-sync/image-to-video", args,
                              est_seconds=int(secs * 20) + 120) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        seed_out = result.get("seed")
        return (_finish(video["url"], "h3max_lipsync")
                + (float(result.get("duration") or secs),
                   int(seed_out) if seed_out is not None else -1))


class ViduQ4Reference:
    """Vidu Q4 Reference — видео по референсам: до 12 картинок и до 3
    mp3-аудио, 3–16 с, 540p–4K. В промпте ссылки на референсы по порядку.

    audio переключает генерацию диалога и звуковых эффектов в самом видео
    (на цену не влияет). Цена за секунду: $0.045 (540p), $0.095 (720p),
    $0.12 (1080p), $0.19 (2K), $0.39 (4K).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip":
                                      "что происходит; до 5000 символов"}),
                "duration": ("INT", {"default": 5, "min": 3, "max": 16}),
                "resolution": (["720p", "1080p", "540p", "2K", "4K"],
                               {"default": "720p"}),
                "aspect_ratio": (["16:9", "9:16", "4:3", "3:4", "1:1"],
                                 {"default": "16:9"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip":
                                           "батч референсов: каждый кадр — отдельная картинка (до 12)"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_audio_1": ("AUDIO", {"tooltip": "mp3-референс 3–16 с (до 3 штук)"}),
                "reference_audio_urls": ("STRING", {"multiline": True, "default": ""}),
                "audio": ("BOOLEAN", {"default": False, "tooltip":
                                      "генерировать диалог и звуки в видео"}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = "fal/Vidu"

    def generate(self, prompt, duration=5, resolution="720p", aspect_ratio="16:9",
                 images_batch=None, reference_1=None, reference_2=None,
                 reference_3=None, reference_4=None, reference_urls="",
                 reference_audio_1=None, reference_audio_urls="", audio=False,
                 seed=-1):
        _require_deps()
        img_refs = (_upload_image_input(images_batch, 12)
                    if images_batch is not None else [])
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(img_refs) < 12:
                img_refs += _upload_image_input(r, 12 - len(img_refs))
        img_refs += _resolve_media_list(reference_urls, 12 - len(img_refs))
        aud_refs = []
        if reference_audio_1 is not None:
            aud_refs.append(_upload_audio_input(reference_audio_1))
        aud_refs += _resolve_media_list(reference_audio_urls, 3 - len(aud_refs))
        if not img_refs:
            raise RuntimeError(
                "Vidu Q4 Reference: нужен хотя бы один референс-кадр "
                "(images_batch или reference_1).")
        args = {"prompt": prompt[:5000], "duration": int(duration),
                "resolution": resolution, "aspect_ratio": aspect_ratio,
                "audio": bool(audio), "reference_image_urls": img_refs}
        if aud_refs:
            args["reference_audio_urls"] = aud_refs
        _seed_arg(args, seed)
        rate = {"540p": 0.045, "720p": 0.095, "1080p": 0.12, "2K": 0.19,
                "4K": 0.39}.get(resolution, 0.095)
        print(f"[fal fal-ai/vidu/q4/reference-to-video] референсов: "
              f"{len(img_refs)} картинок / {len(aud_refs)} аудио, "
              f"ориентировочно ~${rate * duration:.2f} ({duration} с, {resolution})")
        result = _run_request("fal-ai/vidu/q4/reference-to-video", args,
                              est_seconds=duration * 20 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        cover = (result.get("cover_image") or {}).get("url")
        if cover:
            print(f"[fal vidu] обложка: {cover}")
        return _finish(video["url"], "vidu_q4")


class HeyGenVideoReference:
    """HeyGen Video Reference — видео по референсам (до картинок, видео и
    аудио), 5–30 с, 480p–2K. prompt_enhancement: turbo (быстро), quality,
    ultraquality или disabled (промпт как есть).

    Цена за секунду: $0.025 (480p), $0.05 (768p), $0.08 (1080p), $0.095 (2K).
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "duration": ("INT", {"default": 5, "min": 5, "max": 30}),
                "resolution": (["768p", "1080p", "480p", "2k"], {"default": "768p"}),
                "aspect_ratio": (["adaptive", "21:9", "16:9", "4:3", "1:1",
                                  "3:4", "9:16"], {"default": "adaptive"}),
                "prompt_enhancement": (["turbo", "quality", "ultraquality",
                                        "disabled"], {"default": "turbo"}),
            },
            "optional": {
                "images_batch": ("IMAGE", {"tooltip":
                                           "батч референсов: каждый кадр — отдельная картинка"}),
                "reference_1": ("IMAGE",), "reference_2": ("IMAGE",),
                "reference_3": ("IMAGE",), "reference_4": ("IMAGE",),
                "reference_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_video_1": ("VIDEO",),
                "reference_video_urls": ("STRING", {"multiline": True, "default": ""}),
                "reference_audio_1": ("AUDIO",),
                "reference_audio_urls": ("STRING", {"multiline": True, "default": ""}),
                "seed": ("INT", {"default": -1, "min": -1, "max": 2147483647}),
            },
        }

    RETURN_TYPES = RETURN_TYPES + ("INT",)
    RETURN_NAMES = RETURN_NAMES + ("seed",)
    FUNCTION = "generate"
    CATEGORY = "fal/HeyGen"

    def generate(self, prompt, duration=5, resolution="768p",
                 aspect_ratio="adaptive", prompt_enhancement="turbo",
                 images_batch=None, reference_1=None, reference_2=None,
                 reference_3=None, reference_4=None, reference_urls="",
                 reference_video_1=None, reference_video_urls="",
                 reference_audio_1=None, reference_audio_urls="", seed=-1):
        _require_deps()
        img_refs = (_upload_image_input(images_batch, 20)
                    if images_batch is not None else [])
        for r in (reference_1, reference_2, reference_3, reference_4):
            if r is not None and len(img_refs) < 20:
                img_refs += _upload_image_input(r, 20 - len(img_refs))
        img_refs += _resolve_media_list(reference_urls, 20 - len(img_refs))
        vid_refs = []
        if reference_video_1 is not None:
            vurl, _, _, _, _ = _upload_video_input_ex(
                reference_video_1, label="видео-референс", min_duration=0.0)
            vid_refs.append(vurl)
        vid_refs += _resolve_media_list(reference_video_urls, 20 - len(vid_refs))
        aud_refs = []
        if reference_audio_1 is not None:
            aud_refs.append(_upload_audio_input(reference_audio_1))
        aud_refs += _resolve_media_list(reference_audio_urls, 20 - len(aud_refs))
        if not (img_refs or vid_refs or aud_refs):
            raise RuntimeError(
                "HeyGen Video Reference: нужен хотя бы один референс — картинка, "
                "видео или аудио.")
        args = {"prompt": prompt, "duration": int(duration),
                "resolution": resolution, "aspect_ratio": aspect_ratio,
                "prompt_enhancement": prompt_enhancement}
        if img_refs:
            args["reference_image_urls"] = img_refs
        if vid_refs:
            args["reference_video_urls"] = vid_refs
        if aud_refs:
            args["reference_audio_urls"] = aud_refs
        _seed_arg(args, seed)
        rate = {"480p": 0.025, "768p": 0.05, "1080p": 0.08, "2k": 0.095}.get(
            resolution, 0.05)
        print(f"[fal heygen/heygen-video/reference-to-video] референсов: "
              f"{len(img_refs)} картинок / {len(vid_refs)} видео / {len(aud_refs)} аудио, "
              f"ориентировочно ~${rate * duration:.2f} ({duration} с, {resolution})")
        result = _run_request("heygen/heygen-video/reference-to-video", args,
                              est_seconds=duration * 20 + 90) or {}
        video = result.get("video") or {}
        if not video.get("url"):
            raise RuntimeError(f"fal не вернул видео: {result}")
        seed_out = result.get("seed")
        return _finish(video["url"], "heygen_ref") + (
            int(seed_out) if seed_out is not None else -1,)


NODE_CLASS_MAPPINGS = {
    "OmniHumanV2_fal": OmniHumanV2,
    "MinimaxH3MaxLipSync_fal": MinimaxH3MaxLipSync,
    "ViduQ4Reference_fal": ViduQ4Reference,
    "HeyGenVideoReference_fal": HeyGenVideoReference,
    "NanoBanana3Upsample_fal": NanoBanana3Upsample,
    "NanoBanana3Segment_fal": NanoBanana3Segment,
    "NanoBanana3Layers_fal": NanoBanana3Layers,
    "NanoBanana3Perception_fal": NanoBanana3Perception,
    "SeedreamV55Layerize_fal": SeedreamV55Layerize,
    "Ideogram45_fal": Ideogram45,
    "Flux31Video_fal": Flux31Video,
    "Veo31Video_fal": Veo31Video,
    "GeminiOmniVideo_fal": GeminiOmniVideo,
    "Flux3MaxVideo_fal": Flux3MaxVideo,
    "KlingO3Video_fal": KlingO3Video,
    "PixVerseV6Video_fal": PixVerseV6Video,
    "HappyWanVideo_fal": HappyWanVideo,
    "NanoBanana3_fal": NanoBanana3,
    "Flux3KleinGenerate_fal": Flux3KleinGenerate,
    "BirefNetV2_fal": BirefNetV2,
    "ImageOutpaint_fal": ImageOutpaint,
    "RecraftCrispUpscale_fal": RecraftCrispUpscale,
    "Flux2Klein9B_fal": Flux2Klein9B,
    "ZImageTurbo_fal": ZImageTurbo,
    "Seedance2TextToVideo_fal": Seedance2TextToVideo,
    "Seedance2ImageToVideo_fal": Seedance2ImageToVideo,
    "Seedance2ReferenceToVideo_fal": Seedance2ReferenceToVideo,
    "Seedance25Video_fal": Seedance25Video,
    "Seedance25Reference_fal": Seedance25Reference,
    "Seedance25DraftComplete_fal": Seedance25DraftComplete,
    "GPTImage2TextToImage_fal": GPTImage2TextToImage,
    "GPTImage2Edit_fal": GPTImage2Edit,
    "GPTImage25_fal": GPTImage25,
    "GPTImage26_fal": GPTImage26,
    "TopazVideoUpscale_fal": TopazVideoUpscale,
    "FluxVideoUpscale_fal": FluxVideoUpscale,
    "TopazVideoPrecision_fal": TopazVideoPrecision,
    "TopazVideoGenerative_fal": TopazVideoGenerative,
    "TopazVideoCreative_fal": TopazVideoCreative,
    "BytedanceVideoUpscale_fal": BytedanceVideoUpscale,
    "TopazFrameInterpolation_fal": TopazFrameInterpolation,
    "FrameInterpolationFILM_fal": FrameInterpolationFILM,
    "TopazSDRtoHDR_fal": TopazSDRtoHDR,
    "KlingVideo_fal": KlingVideo,
    "Kling4Video_fal": Kling4Video,
    "Kling4Reference_fal": Kling4Reference,
    "KlingImage4_fal": KlingImage4,
    "SAM2Image_fal": SAM2Image,
    "SAM2Video_fal": SAM2Video,
    "EVFSAM_fal": EVFSAM,
    "NanoBananaEdit_fal": NanoBananaEdit,
    "Fibo2Edit_fal": Fibo2Edit,
    "Flux3KleinEdit_fal": Flux3KleinEdit,
    "Flux31Image_fal": Flux31Image,
    "QwenImageMax_fal": QwenImageMax,
    "QwenImage3_fal": QwenImage3,
    "SeedreamV5Pro_fal": SeedreamV5Pro,
    "SeedreamV55_fal": SeedreamV55,
    "Ideogram46_fal": Ideogram46,
    "MAIImage27_fal": MAIImage27,
    "MinimaxH3Image_fal": MinimaxH3Image,
    "Flux2LoraImage_fal": Flux2LoraImage,
    "FluxLoraTrainer_fal": FluxLoraTrainer,
    "MinimaxH3LoraTrainer_fal": MinimaxH3LoraTrainer,
    "QwenImageEditLora_fal": QwenImageEditLora,
    "Wan30Video_fal": Wan30Video,
    "LTX23Video_fal": LTX23Video,
    "LTX23ExtendVideo_fal": LTX23ExtendVideo,
    "LTX23Reframe_fal": LTX23Reframe,
    "MinimaxH3Video_fal": MinimaxH3Video,
    "MinimaxH3Reference_fal": MinimaxH3Reference,
    "MinimaxH3MaxVideo_fal": MinimaxH3MaxVideo,
    "MinimaxH3MaxReference_fal": MinimaxH3MaxReference,
    "MinimaxH3MaxRelight_fal": MinimaxH3MaxRelight,
    "MinimaxH3MaxReframe_fal": MinimaxH3MaxReframe,
    "MinimaxH3MaxRecast_fal": MinimaxH3MaxRecast,
    "MinimaxH3MaxExtend_fal": MinimaxH3MaxExtend,
    "MinimaxH3MaxInsert_fal": MinimaxH3MaxInsert,
    "MinimaxH3Max3DToVideo_fal": MinimaxH3Max3DToVideo,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "OmniHumanV2_fal": "OmniHuman v2 — фото + аудио (fal)",
    "MinimaxH3MaxLipSync_fal": "MiniMax H3 Max Lip Sync (fal)",
    "ViduQ4Reference_fal": "Vidu Q4 Reference-to-Video (fal)",
    "HeyGenVideoReference_fal": "HeyGen Video Reference-to-Video (fal)",
    "NanoBanana3Upsample_fal": "Nano Banana 3 Upsample (fal)",
    "NanoBanana3Segment_fal": "Nano Banana 3 Segment (fal)",
    "NanoBanana3Layers_fal": "Nano Banana 3 Layers / SVG (fal)",
    "NanoBanana3Perception_fal": "Nano Banana 3 Dense Perception (fal)",
    "SeedreamV55Layerize_fal": "Seedream 5.5 Layerize (fal)",
    "Ideogram45_fal": "Ideogram 4.5 (fal)",
    "Flux31Video_fal": "FLUX 3.1 Video (fal)",
    "Veo31Video_fal": "Veo 3.1 Video (fal)",
    "GeminiOmniVideo_fal": "Gemini Omni Flash 1.2 Video (fal)",
    "Flux3MaxVideo_fal": "FLUX 3 Max Video (fal)",
    "KlingO3Video_fal": "Kling o3 Image-to-Video (fal)",
    "PixVerseV6Video_fal": "PixVerse V6 Max (fal)",
    "HappyWanVideo_fal": "Happy Wan Video (fal)",
    "NanoBanana3_fal": "Nano Banana 3 (fal)",
    "Flux3KleinGenerate_fal": "FLUX.3 Klein (fal)",
    "BirefNetV2_fal": "BiRefNet v2 Background Removal (fal)",
    "ImageOutpaint_fal": "Image Outpaint (fal)",
    "RecraftCrispUpscale_fal": "Recraft Crisp Upscale (fal)",
    "Flux2Klein9B_fal": "FLUX.2 klein 9B (fal)",
    "ZImageTurbo_fal": "Z-Image Turbo (fal)",
    "Seedance2TextToVideo_fal": "Seedance 2.0 Text-to-Video (fal)",
    "Seedance2ImageToVideo_fal": "Seedance 2.0 Image-to-Video (fal)",
    "Seedance2ReferenceToVideo_fal": "Seedance 2.0 Reference-to-Video (fal)",
    "Seedance25Video_fal": "Seedance 2.5 Video (fal)",
    "Seedance25Reference_fal": "Seedance 2.5 Reference-to-Video (fal)",
    "Seedance25DraftComplete_fal": "Seedance 2.5 Draft Complete (fal)",
    "GPTImage2TextToImage_fal": "GPT Image 2 (fal)",
    "GPTImage2Edit_fal": "GPT Image 2 Edit (fal)",
    "GPTImage25_fal": "GPT Image 2.5 Flare / Sunburst (fal)",
    "GPTImage26_fal": "GPT Image 2.6 Flare / Sunburst (fal)",
    "TopazVideoUpscale_fal": "Topaz Video Upscale (fal, старый эндпоинт)",
    "FluxVideoUpscale_fal": "FLUX Video Upscale (fal)",
    "TopazVideoPrecision_fal": "Topaz Video Precision (fal)",
    "TopazVideoGenerative_fal": "Topaz Video Generative / Starlight (fal)",
    "TopazVideoCreative_fal": "Topaz Video Creative / Astra 2 (fal)",
    "BytedanceVideoUpscale_fal": "ByteDance Video Upscale (fal)",
    "TopazFrameInterpolation_fal": "Topaz Frame Interpolation / Apollo, Chronos, Aion (fal)",
    "FrameInterpolationFILM_fal": "Frame Interpolation FILM / RIFE (fal)",
    "TopazSDRtoHDR_fal": "Topaz SDR to HDR / Hyperion 2.5 (fal)",
    "KlingVideo_fal": "Kling Video (fal)",
    "Kling4Video_fal": "Kling 4.0 Video (fal)",
    "Kling4Reference_fal": "Kling 4.0 Reference-to-Video (fal)",
    "KlingImage4_fal": "Kling Image 4.0 (fal)",
    "SAM2Image_fal": "SAM 2 Image Segment (fal)",
    "SAM2Video_fal": "SAM 2 Video Segment (fal)",
    "EVFSAM_fal": "EVF-SAM Text Segment (fal)",
    "NanoBananaEdit_fal": "Nano Banana 2 / 2.1 / Pro Edit (fal)",
    "Fibo2Edit_fal": "Bria Fibo 2.0 Edit (fal)",
    "Flux3KleinEdit_fal": "FLUX.3 Klein Edit (fal)",
    "Flux31Image_fal": "FLUX 3.1 Image / Fast (fal)",
    "QwenImageMax_fal": "Qwen Image Max (fal, deprecated → Qwen Image 3)",
    "QwenImage3_fal": "Qwen Image 3 (fal)",
    "SeedreamV5Pro_fal": "Seedream 5.0 Pro (fal)",
    "SeedreamV55_fal": "Seedream 5.5 (fal)",
    "Ideogram46_fal": "Ideogram 4.6 (fal)",
    "MAIImage27_fal": "MAI-Image-2.7 / Flash (fal)",
    "MinimaxH3Image_fal": "MiniMax H3 Image (fal)",
    "Flux2LoraImage_fal": "FLUX.2 LoRA (fal)",
    "FluxLoraTrainer_fal": "FLUX LoRA Trainer (fal)",
    "MinimaxH3LoraTrainer_fal": "MiniMax H3 LoRA Trainer (fal)",
    "QwenImageEditLora_fal": "Qwen-Image Edit LoRA (fal)",
    "Wan30Video_fal": "Wan 3.0 Video (fal)",
    "LTX23Video_fal": "LTX-2.3 Video LoRA (fal)",
    "LTX23ExtendVideo_fal": "LTX-2.3 Extend Video (fal)",
    "LTX23Reframe_fal": "LTX-2.3 Reframe (fal)",
    "MinimaxH3Video_fal": "MiniMax H3 Video LoRA (fal)",
    "MinimaxH3Reference_fal": "MiniMax H3 Reference-to-Video (fal)",
    "MinimaxH3MaxVideo_fal": "MiniMax H3 Max Video (fal)",
    "MinimaxH3MaxReference_fal": "MiniMax H3 Max Reference-to-Video (fal)",
    "MinimaxH3MaxRelight_fal": "MiniMax H3 Max Relight (fal)",
    "MinimaxH3MaxReframe_fal": "MiniMax H3 Max Reframe (fal)",
    "MinimaxH3MaxRecast_fal": "MiniMax H3 Max Recast (fal)",
    "MinimaxH3MaxExtend_fal": "MiniMax H3 Max Extend (fal)",
    "MinimaxH3MaxInsert_fal": "MiniMax H3 Max Insert Scene (fal)",
    "MinimaxH3Max3DToVideo_fal": "MiniMax H3 Max 3D-to-Video (fal)",
}


# ---------------------------------------------------------------------------
# Защита от лишних входов: ComfyUI доносит необъявленные сокеты до метода,
# и без этой обёртки падение выглядит как «got an unexpected keyword argument
# 'image_5'» (или молча проглатывается **kwargs). Здесь — понятная ошибка
# с подсказкой про extra_image_urls, до любых трат на загрузку и генерацию.
# ---------------------------------------------------------------------------

def _install_extra_input_guard():
    import functools
    for _node_id, cls in NODE_CLASS_MAPPINGS.items():
        fn_name = getattr(cls, "FUNCTION", None)
        if not fn_name:
            continue
        orig = getattr(cls, fn_name, None)
        if orig is None or getattr(orig, "_fal_guarded", False):
            continue
        try:
            it = cls.INPUT_TYPES()
        except Exception:
            continue
        allowed = (set(it.get("required", {})) | set(it.get("optional", {}))
                   | set(it.get("hidden", {})))

        def make_guard(orig=orig, allowed=allowed, cls=cls):
            @functools.wraps(orig)
            def guarded(self, *a, **kw):
                extra = sorted(k for k in kw if k not in allowed)
                if extra:
                    refs = [k for k in extra if k.startswith(
                        ("image_", "reference_", "video_", "audio_"))]
                    hint = (" У ноды фиксированное число слотов референсов; "
                            "остальные добавь через extra_image_urls / "
                            "image_urls (локальные пути там тоже работают)."
                            if refs else "")
                    raise RuntimeError(
                        f"{cls.__name__}: необъявленные входы "
                        f"{', '.join(extra)} — нода их не принимает." + hint)
                return orig(self, *a, **kw)
            guarded._fal_guarded = True
            return guarded

        setattr(cls, fn_name, make_guard())


_install_extra_input_guard()
