# ComfyUI Fal API

Кастомные ноды ComfyUI для [fal.ai](https://fal.ai) — 79 узлов поверх облачных моделей:
видео (Seedance, LTX-2.3, MiniMax H3, Kling 4.0 и o3, Wan 3.0, Happy Wan, Veo 3.1, Gemini Omni, FLUX 3 Max, PixVerse), картинки (FLUX, GPT Image,
Qwen, Seedream, Ideogram, Nano Banana, Kling Image, MAI-Image, H3 Image),
апскейл и реставрация, сегментация, обучение LoRA. Локальная видеокарта не нужна — всё считается на стороне fal.

Ключевое отличие от обёрток «один эндпоинт — одна нода»: узлы **сами выбирают режим**
по подключённым входам (нет картинки — text-to-video, есть — image-to-video, подключено
видео — reference), проверяют лимиты провайдера **до отправки задания** и показывают
**оценку стоимости** ещё до запуска — в консоли и прямо в заголовке ноды.

Все ноды пакета вызывают fal API. На каждом компьютере установите пакет из этого репозитория и укажите собственный ключ fal. Загрузка входов и сохранение результатов происходят на компьютере, где запущен ComfyUI.

## Установка

Через **ComfyUI Manager**: `Custom Nodes Manager` → `Install via Git URL` →
`https://github.com/Panicontrol/ComfyUI_Fal_API`

Вручную:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/Panicontrol/ComfyUI_Fal_API
pip install -r ComfyUI_Fal_API/requirements.txt
```

После установки перезапустите ComfyUI.

## Ключ API

Скопируйте `config.ini.example` в `config.ini` и впишите ключ из
[fal.ai/dashboard/keys](https://fal.ai/dashboard/keys):

```ini
[API]
FAL_KEY = ваш-ключ
```

Либо задайте переменную окружения `FAL_KEY`. Файл `config.ini` добавлен в `.gitignore`
и в репозиторий не попадает. На Windows он читается в нескольких кодировках, так что
кириллица в пути не ломает запуск.

## Ноды

### Видео

| Нода | Эндпоинт fal | Что делает |
|---|---|---|
| Seedance 2.0 Text / Image / Reference-to-Video | `bytedance/seedance-2.0/*` (+`fast`, +`mini`) | До 15 с со звуком, до 4K; `fast_mode` и `mini_mode` — дешёвые уровни (до 720p, mini ≈ $0.15/с); reference принимает 9 картинок + 3 видео + 3 аудио |
| Seedance 2.5 Video | `bytedance/seedance-2.5/{text,image}-to-video` (+`flash`) | До 30 с одним дублем, до 4K, первый и последний кадр; `tier` flash — быстрый уровень до 720p; `draft` — черновик в 480p с выходом `draft_id` |
| Seedance 2.5 Reference-to-Video | `bytedance/seedance-2.5/reference-to-video` (+`flash`) | До 30 картинок + 10 видео + 10 аудио, всего 50 файлов (flash: 10 + 5 + 5); `task`: reference, editing (правка видео), extension (продолжение, одно видео до 120 с), auto — см. [лимиты на вход и режим task](#seedance-лимиты-на-вход-и-режим-task) |
| Seedance 2.5 Draft Complete | `bytedance/seedance-2.5/draft/complete` | Досчёт черновика по `draft_id` в 1080p или 4K — тот же дубль; 14 дней, оплачивается сверх черновика |
| LTX-2.3 Video LoRA | `fal-ai/ltx-2.3-22b[/distilled]/{text,image,reference-video}-to-video[/lora]` | t2v / i2v / reference, звук, 3 слота LoRA, LoRA движения камеры |
| LTX-2.3 Extend Video | `fal-ai/ltx-2.3-quality/extend-video[/lora]` | Продолжает ролик вперёд или назад |
| LTX-2.3 Reframe | `fal-ai/ltx-2.3/reframe` | Меняет соотношение сторон, дорисовывая кадр |
| MiniMax H3 Video LoRA | `minimax/h3/{text,image}-to-video[/lora]` | До 4K, нативное стерео, открытые веса → свои LoRA |
| MiniMax H3 Reference-to-Video | `minimax/h3/reference-to-video[/lora]` | 9 картинок + 3 видео + 3 аудио |
| MiniMax H3 Max Video | `minimax/h3-max[-turbo]/{text,image}-to-video` | Пост-тренированный fal вариант, быстрее реального времени |
| MiniMax H3 Max Reference-to-Video | `minimax/h3-max/reference-to-video` | То же с мультимодальными референсами |
| MiniMax H3 Max Relight | `minimax/h3-max/relight` | Переосвещение готового видео по картинке сферы со светом; движение, камера и звук сохраняются |
| MiniMax H3 Max Reframe | `minimax/h3-max/reframe-video` | Смена соотношения сторон с дорисовкой краёв, звук и таймлайн сохраняются; 0.25–300 с, $0.05–0.08/с |
| MiniMax H3 Max Recast | `minimax/h3-max/recast` | Замена людей в видео на людей с фото (до 4), движение, камера и звук сохраняются; 5–30 с, $0.30–0.45/с |
| MiniMax H3 Max Extend | `minimax/h3-max{,-turbo}/extend-video` | Продолжение ролика по промпту на 0.71–15 с, с аудио-референсами; весь ролик или только новое. Max $0.05–0.32/с, Turbo вдвое дешевле |
| MiniMax H3 Max Insert Scene | `minimax/h3-max/insert-video` | Вставка новой сцены 5–13 с между `start_time` и `resume_time` исходника, по промпту и референсам. $0.05–0.06/с |
| MiniMax H3 Max 3D-to-Video | `minimax/h3-max/3d-to-video` | Рендер из Blender / превиз → реалистичное видео: камера и тайминг из ролика, вид из референсов. $0.05–0.16/с |
| Kling Video | `fal-ai/kling-video/<версия>/<тир>/*-to-video` | 2.6 Pro (только image-to-video, со звуком) и 2.1 master (t2v + i2v). Режимы 2.1 pro / standard удалены: их text-to-video снят с fal |
| Kling 4.0 Video | `kling/v4/{text,image}-to-video` (+`flash`) | 3–30 с, 720p/1080p/4K, 10-битный HDR, первый/последний кадр, до 8 ключевых кадров, многосценный `multi_prompt`; flash — 720p, 3–20 с, $0.094/с |
| Kling 4.0 Reference-to-Video | `kling/v4/reference-to-video` (+`flash`), `kling/v4/flash/video-to-video` | До 10 картинок + 5 видео + 7 элементов (персонажи с видами/видео/голосом); `task: editing` на flash — правка исходного ролика; `keep_audio` |
| Happy Wan Video | `alibaba/happy-wan[/prime]/{text,image,reference}-to-video`, `[/prime]/{edit,extend}-video` | Звук, 480p–1080p; оба уровня умеют t2v, i2v, reference (50 картинок / 10 видео / 10 аудио), edit и extend; prime дороже, но до 45 с. $0.05–0.28/с |
| Veo 3.1 | `fal-ai/veo3.1` (+`/image-to-video`) | 4/6/8 с, 720p–4K, нативное аудио, `negative_prompt`, `auto_fix`. $0.20–0.60/с |
| Gemini Omni Flash 1.2 | `google/gemini-omni-flash/v1.2/{text,image,reference}-to-video` | До 15 с, 360p–4K, аудио включено, первый/последний кадр, до 10 картинок и 3 видео-референсов. $0.027–0.246/с |
| FLUX 3.1 Video | `blackforestlabs/flux-3.1[/fast]/{text,image,reference}-to-video` | 5–20 с или auto, 720p–4K; i2v и reference (до 8 картинок/видео/аудио, видео и аудио — первые 20 с); fast дешевле. $0.10–0.44/с |
| FLUX 3 Max Video | `blackforestlabs/flux-3-max/{text,image,keyframes}-to-video` | 5–20 с, 720p–4K, звук, `reasoning_level`, до 10 ключевых кадров с позициями. $0.17–0.80/с |
| Kling o3 Image-to-Video | `fal-ai/kling-video/o3/{standard,pro}/image-to-video` | 3–15 с, первый/последний кадр, `multi_prompt`, аудио. $0.084–0.168/с |
| PixVerse V6 Max | `pixverse/v6/max/{text,image}-to-video` | 1–15 с, 360p–1080p, стили (anime/clay/comic…), multi-clip. $0.054–0.252/с |
| OmniHuman v2 | `bytedance/omnihuman/v2` | Фото человека + аудио → говорящее видео под речь; `prompt` управляет сценой и камерой. $0.105/с |
| MiniMax H3 Max Lip Sync | `minimax/h3-max/lip-sync/image-to-video` | Синхронизация губ по аудио (от 5 с), 480P–2K, `enable_transcription`. $0.05–0.16/с + токены |
| Vidu Q4 Reference | `fal-ai/vidu/q4/reference-to-video` | 12 картинок + 3 аудио, 3–16 с, 540p–4K, диалог/звуки в видео. $0.045–0.39/с |
| HeyGen Video Reference | `heygen/heygen-video/reference-to-video` | Картинки + видео + аудио, 5–30 с, 480p–2K, `prompt_enhancement`. $0.025–0.095/с |
| Wan 3.0 Video | `alibaba/wan-3.0/{text,image,reference}-to-video` | 2–30 с одним дублем, до 1080p, звук; i2v с первым/последним кадром; reference: 10 картинок + 5 видео + 5 аудио, `web_url`/`file_url` через `enable_thinking`. $0.05/0.10/0.20 за секунду |

### Картинки

| Нода | Эндпоинт fal | Что делает |
|---|---|---|
| GPT Image 2 / GPT Image 2 Edit | `openai/gpt-image-2[/edit]` | До 16 референсов, инпейнт по маске |
| GPT Image 2.5 Flare / Sunburst | `openai/gpt-image-2.5/{flare,sunburst}/*` | Качество до `max`, прозрачный фон, отдельный выход `alpha` |
| GPT Image 2.6 Flare / Sunburst | `openai/gpt-image-2.6/{flare,sunburst}/*` | Всё, что 2.5, плюс `reasoning_effort`, правка по рисованной разметке (`markup`), анимированный GIF и векторный SVG |
| Seedream 5.5 | `bytedance/seedream/v5.5/{text-to-image,edit}` | Дешевле 5.0 Pro: $0.03 за 1K/1.5K, $0.0525 за 2K, $0.1185 за 4K; прозрачный фон, до 10 референсов, выход `alpha` |
| Kling Image 4.0 | `kling/v4/{text-to-image,image-to-image}` | Нативные 2K/4K/8K, чёткий текст в кадре, серии до 10 картинок из одного промпта, до 10 референсов + элементы; $0.063–0.157 за картинку |
| FLUX.2 LoRA | `fal-ai/flux-2/lora[/edit]` | Генерация и правка с тремя слотами LoRA |
| Qwen Image Max ⚠️ | `alibaba/qwen-image-3/*` (редирект) | **Deprecated:** эндпоинт `qwen-image-max` снят с fal, нода сама шлёт запросы в Qwen Image 3. Для новых воркфлоу используй **Qwen Image 3** |
| Qwen-Image Edit LoRA | `fal-ai/qwen-image-edit-plus-lora` | Правка по нескольким картинкам с LoRA |
| Seedream 5.0 Pro | `bytedance/seedream/v5/pro/{text-to-image,edit}` | Генерация и редактирование |
| Nano Banana 2 / 2.1 / Pro Edit | `fal-ai/nano-banana-{2,pro}/edit`, `google/nano-banana-2.1/edit` | Правка по референсам (до 14); 2.1 считается по токенам, ~$0.04 за 1K |
| Bria Fibo 2.0 Edit | `bria/fibo-2/edit` | Правка по инструкции, до 4 картинок `<image_1>…`, правка по маске; возвращает VGL (JSON-промпт) для доработки. $0.04 |
| FLUX.3 Klein Edit | `blackforestlabs/flux-3/klein/edit-image` | Правка и композиция по 1–10 референсам, раскладка боксами. Плановая цена ~$0.009 за 1K |
| FLUX 3.1 Image / Fast | `blackforestlabs/flux-3.1/{text-to-image,edit-image}` (+`fast`) | До 10 референсов (≥256 px), 1K/2K/4K, раскладка `bounding_boxes` (в edit — move/resize/remove объектов); fast вдвое дешевле. $0.015–0.28 |
| Nano Banana 3 | `google/nano-banana-3` (+`/edit`) | До **8K**, пропорции до 8:1 и 1:8, прозрачный фон, веб- и графический поиск, `thinking_level`; edit принимает маску, видео и PDF. ≈$0.040 (1K) – $0.400 (8K) |
| Nano Banana 3 Upsample | `google/nano-banana-3/upsample` | Апскейл 1–14 картинок до 2K/4K/8K за один запрос; ≈$0.059–0.400 за кадр |
| Nano Banana 3 Segment | `google/nano-banana-3/segment` | Вырезание объектов на прозрачный RGBA: список объектов, свободный промпт, `marked_image`, `placement`; выход `alpha` |
| Nano Banana 3 Layers / SVG | `google/nano-banana-3/{layer-decomposition,svg-layering}` | `decompose` — 3–6 полноразмерных PNG-слоёв; `svg` — редактируемый многослойный SVG (превью + текст SVG), до 14 референсов |
| Nano Banana 3 Dense Perception | `google/nano-banana-3/dense-perception` | Карты пиксель-в-пиксель: `instance_segmentation`, `metric_depth`, `surface_normals` |
| Seedream 5.5 Layerize | `bytedance/seedream/v5.5/layerize` | База + до 99 слоёв PNG, OCR форматированного текста; $0.03–0.0405 за слой + $0.012 |
| Ideogram 4.5 | `ideogram/v4.5` (+`/edit`) | low/medium/high за $0.03/0.06/0.10 (edit: very_low $0.008, high $0.22), `magic_prompt`, маска, до 4 референсов, выход `alpha` |
| FLUX.3 Klein | `blackforestlabs/flux-3/klein/text-to-image` | Генерация по подробным подписям, `bounding_boxes`, 256–4096 px. $0.008–0.036 |
| FLUX.2 klein 9B | `fal-ai/flux-2/klein/9b` (+`/edit`) | 4–8 шагов, до 4 референсов; $0.009/МП (t2i), $0.011/МП (edit) |
| Z-Image Turbo | `fal-ai/z-image/turbo` | 6B-модель Tongyi, 1–8 шагов, `acceleration`; $0.005 за МП |
| Qwen Image 3 | `alibaba/qwen-image-3/{text-to-image,edit}` | 1–3 референса (порядок важен: image 1…3), промпт до 5000 символов, $0.04 за 1K / $0.075 за 2K |
| Ideogram 4.6 | `ideogram/v4.6` (+`/edit`) | Типографика; edit: источник + до 4 референсов + маска (чёрное = править, нода инвертирует сама), `edit_precision: high` — точечная правка; прозрачный фон, выход `alpha` |
| MAI-Image-2.7 / Flash | `microsoft/mai-image-2.7/{text-to-image,edit}` (+`flash`) | До 5 референсов, 1K/2K, прозрачный фон + `alpha`; flash ≈ втрое дешевле; токенная оплата |
| MiniMax H3 Image | `minimax/h3-image/{text-to-image,edit}` (+`highspeed`) | До 16 референсов (128–8192 px), до 4 LoRA (standard), размер до 20 МП; highspeed быстрее, выход ×2; печатает фактические токены и цену |

### Апскейл и реставрация

| Нода | Эндпоинт fal | Что делает |
|---|---|---|
| Topaz Video Precision | `topaz/upscale/video/precision` | 21 модель без дорисовки: Proteus, Iris, Dione, Artemis, Gaia, Rhea, Theia |
| Topaz Video Generative / Starlight | `topaz/upscale/video/generative` | Диффузионный проход Starlight, Fast 2 вдвое дешевле |
| Topaz Video Creative / Astra 2 | `topaz/upscale/video/creative` | Дорисовка деталей по промпту, самый дорогой тир |
| ByteDance Video Upscale | `fal-ai/bytedance-upscaler/upscale/video` | До 8K, вывод в 10 и 12 бит, пресеты aigc / old_film / ugc |
| Topaz Video Upscale (старый эндпоинт) | `fal-ai/topaz/upscale/video` | Единый эндпоинт прошлого поколения, оставлен для совместимости |
| FLUX Video Upscale | `blackforestlabs/flux-video-upscale` | FLUX 3, режимы precise / creative, вход до 20 с |

### Интерполяция кадров и HDR

| Нода | Эндпоинт | Что делает |
|---|---|---|
| Topaz Frame Interpolation | `topaz/interpolate/video` | Apollo / Chronos / Aion: смена частоты до 120 fps и слоумо до 8x |
| Frame Interpolation FILM / RIFE | `fal-ai/film/video`, `fal-ai/rife/video` | Дешёвая интерполяция для черновиков и анимации, $0.0013 за секунду вычислений |
| Topaz SDR to HDR | `topaz/sdr-to-hdr/video` | Hyperion 2.5: SDR → HDR10, 10-битный ProRes 422 HQ или H.265 |

### Апскейл, фон и расширение кадра

| Нода | Эндпоинт fal | Что делает |
|---|---|---|
| Recraft Crisp Upscale | `fal-ai/recraft/upscale/crisp` | Увеличение с проработкой мелких деталей и лиц; $0.004 за картинку независимо от размера |
| BiRefNet v2 Background Removal | `fal-ai/birefnet/v2` | Вырезание фона: 6 вариантов модели, разрешение до 2304², отдельная маска. $0.0006/с вычислений |
| Image Outpaint | `fal-ai/image-apps-v2/outpaint` | Дорисовка за границами кадра: поля до 700 px на сторону, `zoom_out_percentage`; ≈$0.035/МП |

### Сегментация, LoRA, утилиты

| Нода | Эндпоинт fal | Что делает |
|---|---|---|
| SAM 2 Image / Video Segment | `fal-ai/sam2/{image,video}` | Маски по точкам и боксам, трекинг по ролику |
| EVF-SAM Text Segment | `fal-ai/evf-sam` | Маска по текстовому описанию объекта |
| FLUX LoRA Trainer | `fal-ai/flux-lora-fast-training`, `fal-ai/flux-lora-portrait-trainer` | Обучение LoRA прямо из IMAGE-батча графа |
| MiniMax H3 LoRA Trainer | `minimax/h3/{t2v,i2v,flf2v,ref2va}/trainer` | LoRA для H3 из папки клипов с капшнами; цена max(100, шагов) × $0.005–0.015 |

## Seedance: лимиты на вход и режим task

Лимиты взяты из схем fal на ноябрь 2026. В колонке «Нода» — что нода делает сама до
запуска. Всё остальное проверяет fal, и отказ приходит уже после загрузки файлов.

### Seedance 2.5

| Вход | Лимит fal | Нода |
|---|---|---|
| Картинки-референсы: `image_1`…`image_4`, `image_urls` | До 30 штук, у flash до 10. JPG, PNG, WebP, BMP, TIFF, GIF, HEIC, HEIF, до 30 МБ каждая | Каждый кадр батча — отдельная картинка, грузится как PNG. Лишние сверх лимита отбрасываются |
| Видео-референсы: `video_1`…`video_3`, `video_refs` | До 10 штук, у flash до 5. MP4 или MOV. Каждое 1.8–30.2 с и до 200 МБ, в сумме до 30.2 с. Сторона кадра 300–6000 px, отношение сторон от 0.4 до 2.5, 24–60 fps | Ролик грузится как есть, без перекодировки. Размер кадра, отношение сторон, fps и вес файла проверяются до любой загрузки: не подходит — ошибка с названием причины (23.976 fps проходит как 24). Короче 1.8 с — тоже ошибка. Длиннее 30.2 с или сумма больше 30.2 с — только предупреждение в консоли. Ролики, заданные ссылкой в `video_refs`, проверить нечем — их проверит fal |
| Аудио-референсы: `audio_1`…`audio_3`, `audio_refs` | До 10 штук, у flash до 5. MP3 или WAV. Каждое 1.8–30.2 с и до 15 МБ, в сумме до 30.2 с | Грузится как WAV 16 бит. Длительность нода не проверяет |
| Всего файлов | До 50. Для flash общий лимит fal не называет, по типам выходит 20 | Больше — ошибка до запуска. Нужен хотя бы один референс |
| Первый и последний кадр: `image`, `end_image` у Seedance 2.5 Video | Те же форматы, до 30 МБ. С картинкой отношение сторон всегда берётся из неё | Берётся первый кадр батча; `aspect_ratio` не отправляется |
| `prompt` | Обязателен только без картинки (text-to-video) | — |
| `duration` | 4–30 с или auto | `duration_override` округляется и зажимается в 4–30 |
| `resolution` | 480p, 720p, 1080p, 4k. У flash только 480p и 720p | flash с 1080p или 4k — ошибка до запуска |
| `draft` | Только standard. Черновик всегда 480p, `draft_id` действует 14 дней и только с того же аккаунта fal | flash с `draft` — ошибка до запуска |

На что обратить внимание: видео-референс со стороной кадра больше 6000 px, с отношением
сторон больше 2.5 (например панорама 7204×2304) или на 12 и 16 fps не пройдёт — нода
остановит граф до загрузки. Такой ролик нужно сначала уменьшить, обрезать или поднять
до 24 fps.

### Режим `task` у Seedance 2.5 Reference

| `task` | Что делает | Что важно |
|---|---|---|
| `reference` (по умолчанию) | Медиа — ориентир: персонаж, место, стиль, движение, звук | `duration` и `aspect_ratio` работают как обычно |
| `editing` | Правит ролик из видео-входа по промпту | Нужно видео, без него нода выдаст ошибку. fal сам ставит `duration` и `aspect_ratio` в auto: виджеты `duration`, `duration_override` и `aspect_ratio` не действуют, длина и отношение сторон берутся из ролика. Ролик — до 30.2 с |
| `extension` | Продолжает ролик | Нужно видео. Если оно одно, принимается до 120 с, но в модель уходят только последние 30.2 с. `aspect_ratio` fal ставит в auto, `duration` действует |
| `auto` | Тип задачи не задаётся | Модель сама решает по промпту и референсам, править, продолжать или генерировать |

Общее для всех значений `task`:

- **Ссылки в промпте.** На файлы ссылаются как `@Image1`, `@Video1`, `@Audio1`. Нумерация
  идёт по порядку входов: сначала `image_1`…`image_4` (кадры батча подряд), затем строки
  `image_urls`; у видео и аудио так же.
- **Цена с видео на входе.** Оплачиваются секунды входного видео вместе с выходными, зато
  весь запрос идёт по сниженному тарифу, примерно ×0.6. Правка 10-секундного ролика в 720p —
  это 20 оплаченных секунд по $0.28, около $5.5. Оценка в заголовке ноды длину входа не
  знает; точнее считает строка в консоли.
- **Чего fal не пишет.** Входит ли исходный ролик в результат `extension` и как
  оплачивается вход длиннее 30.2 с, в документации fal не сказано, и на реальных вызовах
  это не проверялось. Проверьте на коротком тесте в 480p.

### Seedance 2.0 и 1.5 Pro

| Вход | Лимит fal | Нода |
|---|---|---|
| Картинки-референсы 2.0 | До 9 штук, до 30 МБ каждая | Лишние отбрасываются |
| Видео-референсы 2.0 | До 3 штук, в сумме 2–15 с и меньше 50 МБ. Кадр — примерно от 480p (640×640) до 720p (834×1112) | Ролик короче 2 с или сумма больше 15 с — ошибка до запуска. Размер кадра и вес файла нода не проверяет |
| Аудио-референсы 2.0 | До 3 штук, в сумме до 15 с, до 15 МБ каждое | Длительность нода не проверяет |
| Всего файлов 2.0 | До 12. Нужна хотя бы одна картинка или видео: одного аудио мало | Не проверяет |
| `prompt` у 2.0 Reference | Обязателен | — |
| `duration` | 2.0: 4–15 с или auto. 1.5 Pro: 4–12 с | `duration_override` зажимается в эти пределы |
| `resolution` | 2.0: 480p, 720p, 1080p, 4k; у fast и mini только 480p и 720p. 1.5 Pro: 480p, 720p, 1080p | fast или mini с 1080p / 4k — нода понижает до 720p и пишет об этом в консоль |
| Первый и последний кадр | 2.0: до 30 МБ. Для 1.5 Pro fal лимитов на файлы не называет | Берётся первый кадр батча |

## Kling 4.0: уровни, лимиты и тарифы

Два уровня: **standard** — 3–30 с, 720p/1080p/4K, HDR; **flash** — быстрее и дешевле,
только 720p и 3–20 с, без end-кадра, ключевых кадров, HDR и голосов. Нода сама
понижает разрешение и зажимает длительность для flash, а несовместимые входы
останавливает до запуска.

| Вход | Лимит fal | Нода |
|---|---|---|
| Картинки | До 10 (с first/last), сторона ≥300 px, отношение сторон 0.4–2.5, ≤30 МБ | Размер и пропорции кадра проверяются до загрузки |
| Видео-референсы | До 5; standard 3–30 с каждый и ≤30 с суммарно, flash 3–20 с и ≤20 с (с видео элементов); кадр 700–4553 px, 24–60 fps, ≤300 МБ | Всё проверяется до загрузки; сумма считается по известным длительностям |
| Элементы | До 7, из них до 3 с видео (3–8 с); у standard до 3 голосов | JSON-массив, локальные пути загружаются сами |
| Исходник для `editing` (flash) | 3–20 с, кадр 700–4553 px, ≤300 МБ | Проверяется до загрузки; `duration = 0` — длина из исходника |

Элементы задаются JSON-массивом в виджете `elements`:

```json
[{"frontal_image_url": "https://.../hero.png",
  "reference_image_urls": ["https://.../hero_side.png"],
  "voice_id": "..."}]
```

В промпте ссылки: `@Image1`, `@Video1`, `@Element1`, `@Voice1`. `multi_prompt` —
JSON-массив сцен `[{"prompt": "...", "duration": 5}, ...]`, длительность ролика —
сумма сцен. Голоса создаются эндпоинтом `fal-ai/kling-video/create-voice`.

**Тарифы** ($ за секунду выхода): standard — $0.157 (720p), $0.235 (1080p),
$0.549 (4K); HDR добавляет $0.047/с (1080p) или $0.078/с (4K). С видео-референсами
тариф снижен — $0.094 / $0.141 / $0.329, но оплачиваются вход+выход с минимумом
в два выхода. Flash — $0.094/с, с видео — $0.063/с на выход + max(вход, выход).
Оценка в заголовке ноды длину входа не знает — точнее считает строка в консоли.

**Kling Image 4.0** считается за картинку: $0.063 (2K), $0.094 (4K), $0.157 (8K),
плюс $0.003 за референс/элемент на запрос. `result_type = series` возвращает
связную серию (слайды, комикс) — оплата за каждую картинку серии.

## GPT Image 2.6 и Seedream 5.5: что нового

**GPT Image 2.6** (flare/sunburst, тарифы как у 2.5): `reasoning_effort` управляет
тем, сколько модель планирует до рендера — low дешевле, high помогает плотному
тексту и сложным раскладкам. `markup` + `markup_alpha` — правка по рисованным
пометкам: прозрачный PNG с кругами/стрелками того же размера, что первая
картинка (несовместимо с `mask`). `output_format = gif` возвращает анимацию
(`frame_count` 2–16 кадров, `frame_duration_ms`), кадры приходят батчем IMAGE;
`svg` — вектор только из текста (`num_images = 1`, выбор `svg_model`), для
растеризации нужен `cairosvg`, иначе ссылка попадёт в текст ошибки.

**Seedream 5.5** дешевле 5.0 Pro примерно вдвое: $0.03 за 1K/1.5K, $0.0525 за 2K,
$0.1185 за 4K (кастомный размер — по площади: ≤2 601 123 px / ≤4 624 220 px /
≤8 294 400 px); edit добавляет $0.012 за входную картинку на каждый выход.
Появился уровень `auto_1.5K` и прозрачный фон (`background = transparent`,
только png) — альфа приходит отдельным выходом. Свой размер проверяется до
запуска: 921 600–8 294 400 px, отношение сторон от 1:16 до 16:1. Seed у
эндпоинта нет.

## Новые генераторы с референсами: FLUX 3.1, Qwen 3, Ideogram 4.6, MAI 2.7, H3 Image

**FLUX 3.1** — цена только от resolution: standard $0.03/0.06/0.28 (1K/2K/4K),
fast $0.015/0.04/0.11; референсы (до 10, ≥256 px) цену не меняют. В edit
`bounding_boxes` умеет переносить/менять размер/убирать объекты с референсов
(`source_image_index` + `source_box` → `target_box`).

**Qwen Image 3** — edit требует 1–3 картинки, порядок важен («image 1…3» в
промпте); промпт до 5000 символов (китайский/английский). Свой размер —
от 512×512 до 2048×2048 px; $0.04 за 1K, $0.075 за 2K.

**Ideogram 4.6** — качество very_low/low/medium/high: ≤2K $0.008/0.03/0.06/0.10,
>2K $0.06/0.12/0.20 (very_low только ≤2K). Edit с `edit_precision: high` дороже:
$0.22 (≤2K) / $0.60 (>2K), зато нетронутые пиксели восстанавливаются. Маска —
чёрное = править (нода инвертирует маску ComfyUI сама); с маской до 3 референсов,
без — до 4. Прозрачный фон и свои размеры — только regular без маски.

**MAI-Image-2.7** — токены ≈ px/1024 на картинку: standard $34/1M выходных
(1024² ≈ $0.035), flash $10/1M (≈ $0.010); входные картинки ≈ +$0.008 за штуку.
Сторона ≥768 px, сумма ≤4 194 304 px; 2K удваивает стороны пресетов.

**MiniMax H3 Image** — примеры MiniMax: standard 1K $0.022, 2K $0.023, 4K $0.069;
highspeed 1K $0.035, 2K $0.036, 4K ≈ $0.136; edit +≈$0.004 за референс (highspeed ×2),
LoRA — надбавка. Размер до 20 МП (стороны 468–7745, пропорции 1:3–3:1),
референсы 128–8192 px. После запуска нода печатает фактические токены и точную
цену из `usage` — оценка до запуска ориентировочная.

## Обучение LoRA для MiniMax H3

Нода **MiniMax H3 LoRA Trainer** принимает папку (или готовый `.zip`, или URL архива).
Из папки в архив попадают только файлы, которые нужны выбранному режиму:

```
dataset/
  clip01.mp4              # клипы: .mp4 .mov .avi .mkv, лучше от 10 штук
  clip01.txt              # капшн, необязательно; trigger_phrase добавится в начало
  clip01.first_frame.png  # i2v, flf2v: свой первый кадр (иначе берётся из клипа)
  clip01.last_frame.png   # flf2v: свой последний кадр
  clip01.ref_1.png        # ref2va: референсы ref_1..ref_4 — картинка, видео или звук
```

| Режим | Генерация с LoRA | $ за шаг |
|---|---|---|
| `t2v` | MiniMax H3 Video LoRA без картинки | 0.005 |
| `i2v` | MiniMax H3 Video LoRA с `image` | 0.01 |
| `flf2v` | MiniMax H3 Video LoRA с `image` + `end_image` | 0.01 |
| `ref2va` | MiniMax H3 Reference-to-Video | 0.015 |

Оплачивается max(100, `number_of_steps`) шагов: 2000 шагов по умолчанию в t2v стоят $10.
`number_of_frames` должно давать остаток 5 при делении на 17 (22, 39, 56, 73, 90, 107, 124),
другое значение нода округлит. Картинки как обучающие файлы fal не принимает. Если клип
разрезается на сцены (`split_input_into_scenes`), его доп. файлы не используются. Готовая
LoRA скачивается в `models/loras`, существующий файл с тем же именем не перезаписывается.

## Как это устроено

**Выходы.** Видео-ноды отдают `video` (нативный тип VIDEO), `video_url` и `local_path` —
файл уже скачан в `output`. Картиночные отдают `images` и `image_urls` (единые имена
во всех нодах, включая Fibo 2.0). У части нод есть дополнительные выходы: `seed` и
`draft_id` у Seedance 2.5, `expanded_prompt` у H3 Max, `actual_prompt` у H3 Image,
(GPT Image 2.5/2.6, Seedream 5.5, Ideogram 4.6, MAI-Image-2.7).

**Референсы: `images_batch` вместо десятка сокетов.** У картиночных нод есть
вход `images_batch` (IMAGE): **каждый кадр батча становится отдельным референсом**.
Подключите Load Image с очередью или любой нод, отдающий батч, — и все кадры уйдут
референсами, до лимита модели (16 у GPT Image / H3 Image, 10 у Seedream 5.5 /
FLUX 3.1, 14 у Nano Banana, 5 у MAI, 4 у Ideogram 4.6, 3 у Qwen 3). Порядок:
сначала кадры батча, потом сокеты `image_N`, потом строки `extra_image_urls` /
`image_urls` (там тоже работают локальные пути). Лишние сверх лимита отбрасываются
с предупреждением в консоли, а IMAGE-сокет сверх объявленных даёт понятную ошибку.

**Значения виджетов = идентификаторы.** Поля `model`, `mode`, `video_output_type`
принимают короткие стабильные значения (`flare`/`sunburst`, `precise`/`creative`,
`mp4`/`webm`/`mov`/`gif`, `22b`/`22b-distilled`, `max`/`turbo`) — одинаковые у t2i и
edit одной модели, чтобы скрипты не ломались. Старые человекочитаемые подписи
оставлены алиасами для совместимости с сохранёнными воркфлоу.

**Seed.** Где эндпоинт fal поддерживает seed, он выведен виджетом и возвращается
выходом. У FLUX 3.1, Seedream 5.5, MAI-Image-2.7, Kling Image 4.0 и H3 Image
эндпоинты seed не принимают — повторить кадр точно нельзя; если fal вернёт seed
или фактический промпт, нода напечатает их в консоль (H3 Image отдаёт `actual_prompt`
и реальные токены/цену из `usage`).

**Prompt expansion.** По умолчанию выключен у Qwen Image 3 / Max, Ideogram 4.6
и H3 Image — промпт идёт как есть, без молчаливого LLM-переписывания (важно для
сравнения моделей). Включается виджетом `enable_prompt_expansion`.

**Оценка стоимости** считается до запуска по тарифам fal и выводится зелёной строкой в
заголовке ноды (`web/seedance_cost.js`) и в консоль. Для токенных моделей используется
формула провайдера, для посекундных — тир разрешения.

**Устойчивость.** Повторы при временных сбоях шлюза fal (502/503/504) и при обрыве
скачивания с CDN; если результат сгенерирован, но не скачался, ссылка попадает в текст
ошибки, чтобы забрать файл вручную. Битые таймкоды контейнера (типичная беда рендеров из
Unreal и NLE) чинятся перекодировкой через PyAV с запасным вариантом на ffmpeg.

**Проверки до оплаты.** Лимиты длительности и количества референсов, доступность LoRA по
ссылке (закрытые репозитории Hugging Face отдают серверам fal 403 — нода скажет об этом
заранее), размер LoRA против лимита в 1 ГБ, кратность размеров.

**Прогресс** идёт в стандартный прогресс-бар ComfyUI, отмена по Ctrl+C снимает задание и
на стороне fal.

## Требования

Python 3.10+, ComfyUI любой свежей версии, пакеты из `requirements.txt`
(`fal-client`, `requests`, `pillow`). Для перекодировки битых контейнеров желателен
`av` (PyAV) или `ffmpeg` в `PATH` — оба обычно уже стоят вместе с ComfyUI.

## Лицензия

MIT — см. [LICENSE](LICENSE).
