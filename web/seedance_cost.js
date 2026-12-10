// Живая оценка стоимости генерации на нодах fal/Seedance и fal/GPT Image.
// Цена рисуется в заголовке ноды и пересчитывается при каждой перерисовке
// по текущим значениям виджетов — ещё до запуска генерации.
import { app } from "../../scripts/app.js";

const RES_H = { "480p": 480, "720p": 720, "1080p": 1080, "4k": 2160 };

// Seedance: токены = w*h*24*сек/1024. Тарифы fal на ноябрь 2026, $ за токен
// (те же числа, что в nodes.py).
const S2_RATE = 0.014 / 1000;        // 2.0 standard: 480p, 720p, 1080p
const S2_4K_RATE = 0.008 / 1000;     // 2.0 standard: 4k
const S2_FAST_RATE = 0.0112 / 1000;  // 2.0 fast
const S2_MINI_RATE = 0.007 / 1000;   // 2.0 mini
const S15_AUDIO_RATE = 2.4 / 1e6;    // $ за токен со звуком
const S15_RATE = 1.2 / 1e6;          // $ за токен без звука
const S25_RATE = { "480p": 0.0214, "720p": 0.0214, "1080p": 0.0234, "4k": 0.0094 };
const S25_FLASH_RATE = 0.014;        // 2.5 flash: ~$0.30/с на 720p

// Seedance 2.5: в токены входит и длительность входного видео, а с
// видео-референсом весь запрос считается по сниженному тарифу (примерно ×0.6).
// Длительность входа фронтенду неизвестна, поэтому оценка — только по выходу.
// Черновик всегда считается в 480p; flash умеет только 480p и 720p.
function seedance25Cost(v, { ref = false } = {}) {
  const flash = v.tier === "flash";
  const res = v.draft ? "480p" : v.resolution;
  if (flash && (v.draft || res === "1080p" || res === "4k")) {
    return v.draft ? "flash: без черновика" : "flash: до 720p";
  }
  const [w, h] = pxDims(res, v.aspect_ratio);
  const rate = (flash ? S25_FLASH_RATE : (S25_RATE[res] ?? 0.0214)) / 1000;
  const perSec = ((w * h * 24) / 1024) * rate;
  const tail = (v.draft ? " черновик" : "") + (ref ? " ×0.6 c видео" : "");
  const dur = v.duration;
  if (dur === "auto" || dur === undefined || dur === null) {
    return `≈ ${fmt(perSec * 4)}–${fmt(perSec * 30)}${tail}`;
  }
  return `≈ ${fmt(perSec * parseInt(dur, 10))}${tail}`;
}

// досчёт черновика: длительность ролика фронтенду неизвестна — цена за секунду
function seedance25CompleteCost(v) {
  const [w, h] = pxDims(v.resolution, "16:9");
  const perSec = ((w * h * 24) / 1024) * ((S25_RATE[v.resolution] ?? 0.0234) / 1000);
  return `≈ ${fmt(perSec)}/с сверх черновика`;
}

// GPT Image 2: $ за изображение (пиксели -> {low, medium, high})
const GPT_PRICES = [
  [1024 * 768,  { low: 0.005, medium: 0.037, high: 0.145 }],
  [1024 * 1024, { low: 0.006, medium: 0.053, high: 0.211 }],
  [1024 * 1536, { low: 0.005, medium: 0.042, high: 0.165 }],
  [1920 * 1080, { low: 0.005, medium: 0.040, high: 0.158 }],
  [2560 * 1440, { low: 0.007, medium: 0.056, high: 0.222 }],
  [3840 * 2160, { low: 0.012, medium: 0.101, high: 0.401 }],
];
const GPT_PRESET_PX = {
  auto: 1024 * 1024, square: 1024 * 1024, square_hd: 1536 * 1536,
  portrait_4_3: 768 * 1024, portrait_16_9: 1080 * 1920,
  landscape_4_3: 1024 * 768, landscape_16_9: 1920 * 1080,
};

function widgetValues(node) {
  const vals = {};
  for (const w of node.widgets || []) vals[w.name] = w.value;
  return vals;
}

function pxDims(resolution, aspect) {
  const h = RES_H[resolution] || 720;
  let ar = aspect && aspect !== "auto" ? aspect : "16:9";
  const parts = ar.split(":").map(Number);
  const w = parts.length === 2 && parts[0] > 0 && parts[1] > 0
    ? Math.round((h * parts[0]) / parts[1])
    : Math.round((h * 16) / 9);
  return [w, h];
}

// пиксели пресетов fal image_size
const PRESET_PX = {
  square_hd: 1024 * 1024, square: 512 * 512,
  landscape_4_3: 1024 * 768, portrait_4_3: 768 * 1024,
  landscape_16_9: 1024 * 576, portrait_16_9: 576 * 1024,
};

function fmt(x) {
  return "$" + (x < 0.1 ? x.toFixed(3) : x.toFixed(2));
}

function seedanceCost(v, { v15 = false, durMax = 15 } = {}) {
  // fast и mini у 2.0 считают максимум 720p — нода понижает разрешение сама
  const cheap = !v15 && (v.mini_mode || v.fast_mode);
  const res = cheap && (v.resolution === "1080p" || v.resolution === "4k") ? "720p" : v.resolution;
  const [w, h] = pxDims(res, v.aspect_ratio);
  const tokensPerSec = (w * h * 24) / 1024;
  let rate;
  if (v15) rate = v.generate_audio ? S15_AUDIO_RATE : S15_RATE;
  else if (v.mini_mode) rate = S2_MINI_RATE;
  else if (v.fast_mode) rate = S2_FAST_RATE;
  else rate = res === "4k" ? S2_4K_RATE : S2_RATE;
  const perSec = tokensPerSec * rate;
  const dur = v.duration;
  if (dur === "auto" || dur === undefined || dur === null) {
    return `≈ ${fmt(perSec * 4)}–${fmt(perSec * durMax)}`;
  }
  return `≈ ${fmt(perSec * parseInt(dur, 10))}`;
}

// GPT Image 2.5: пять уровней качества; таблицы Flare и Sunburst совпадают.
const GPT25_PRICES = [
  [1024 * 768,  { low: 0.00402, medium: 0.00903, high: 0.03612, xhigh: 0.06420, max: 0.14445 }],
  [1024 * 1024, { low: 0.00588, medium: 0.01317, high: 0.05268, xhigh: 0.09366, max: 0.21072 }],
  [1024 * 1536, { low: 0.00474, medium: 0.01029, high: 0.04116, xhigh: 0.07377, max: 0.16464 }],
  [1920 * 1080, { low: 0.00441, medium: 0.01029, high: 0.03960, xhigh: 0.07041, max: 0.15840 }],
  [2560 * 1440, { low: 0.00615, medium: 0.01434, high: 0.05529, xhigh: 0.09828, max: 0.22110 }],
  [3840 * 2160, { low: 0.01113, medium: 0.02595, high: 0.10008, xhigh: 0.17790, max: 0.40026 }],
];

function gpt25Cost(v) {
  const px = (v.custom_width > 0 && v.custom_height > 0)
    ? v.custom_width * v.custom_height
    : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
  let best = GPT25_PRICES[0];
  for (const row of GPT25_PRICES) {
    if (Math.abs(row[0] - px) < Math.abs(best[0] - px)) best = row;
  }
  const q = v.quality === "auto" || !v.quality ? "high" : v.quality;
  return `≈ ${fmt((best[1][q] ?? best[1].high) * (v.num_images || 1))}`;
}

function gptCost(v) {
  let px;
  if (v.custom_width > 0 && v.custom_height > 0) px = v.custom_width * v.custom_height;
  else px = GPT_PRESET_PX[v.image_size] || 1024 * 1024;
  let best = GPT_PRICES[0];
  for (const row of GPT_PRICES) {
    if (Math.abs(row[0] - px) < Math.abs(best[0] - px)) best = row;
  }
  const q = v.quality === "auto" || !v.quality ? "high" : v.quality;
  const n = v.num_images || 1;
  return `≈ ${fmt(best[1][q] * n)}`;
}

// Nano Banana: $ за изображение по модели и разрешению
const NB_PRICE = {
  "nano-banana-2":   { "0.5K": 0.06, "1K": 0.08, "2K": 0.12, "4K": 0.16 },
  "nano-banana-pro": { "0.5K": 0.15, "1K": 0.15, "2K": 0.15, "4K": 0.30 },
};

function nanoBananaCost(v) {
  if (v.model === "nano-banana-2.1") {
    // токены Google: выходная картинка + 1 входная + короткий промпт, без размышлений
    const out = { "1K": 1120, "2K": 1680, "4K": 3780 }[v.resolution] ?? 1120;
    const per = (out * 35.294 + (1120 + 100) * 1.764) / 1e6;
    return `≈ ${fmt(per * (v.num_images || 1))}+`;
  }
  const table = NB_PRICE[v.model] || NB_PRICE["nano-banana-2"];
  const per = table[v.resolution] ?? 0.08;
  return `≈ ${fmt(per * (v.num_images || 1))}`;
}

// MiniMax H3: $/с по разрешению. Приоритет длительности тот же, что в ноде:
// duration_override (секунды) -> duration_frames (кадры при 24 fps) -> duration.
function h3Cost(v) {
  const rate = { "768P": 0.08, "2K": 0.13, "4K": 0.16 }[v.resolution] ?? 0.13;
  return `≈ ${fmt(rate * h3Seconds(v))}`;
}

// H3 Max: $/с по разрешению; Turbo вдвое дешевле. Базовый тариф после промо.
const H3MAX_RATE = {
  max: { "480P": 0.05, "768P": 0.08 },
  turbo: { "480P": 0.025, "768P": 0.04 },
};

function h3Seconds(v) {
  let d;
  if (v.duration_override > 0) d = Math.round(v.duration_override);
  else if (v.duration_frames > 0) d = Math.round(v.duration_frames / 24);
  else d = v.duration || 5;
  return Math.max(5, Math.min(15, d));
}

function h3MaxCost(v) {
  const tier = /turbo/i.test(String(v.model || "")) ? "turbo" : "max";
  const rate = H3MAX_RATE[tier][v.resolution] ?? H3MAX_RATE[tier]["768P"];
  return `≈ ${fmt(rate * h3Seconds(v))}`;
}

// Kling 4.0: $/с по разрешению; HDR дороже, flash только 720p.
// У Reference длина входных видео фронтенду неизвестна — «+» значит,
// что с видео-референсом к оценке добавятся оплачиваемые входные секунды.
const KLING4_RATE = { "720p": 0.157, "1080p": 0.235, "4k": 0.549 };
const KLING4_HDR = { "1080p": 0.047, "4k": 0.078 };

function kling4Cost(v, { ref = false } = {}) {
  const flash = v.tier === "flash";
  const res = flash ? "720p" : v.resolution;
  let secs = Math.max(3, Math.min(flash ? 20 : 30, v.duration || 5));
  try {
    const shots = JSON.parse(v.multi_prompt || "");
    if (Array.isArray(shots) && shots.length) {
      secs = shots.reduce((s, x) => s + (parseInt(x.duration, 10) || 5), 0);
    }
  } catch (e) { /* не JSON — считаем по duration */ }
  if (flash) return `≈ ${fmt(0.094 * secs)}${ref ? "+" : ""}`;
  let per = KLING4_RATE[res] ?? 0.235;
  if (v.hdr && KLING4_HDR[res]) per += KLING4_HDR[res];
  return `≈ ${fmt(per * secs)}${ref ? "+" : ""}`;
}

// GPT Image 2.6: те же токенные тарифы, что у 2.5; таблица снята при
// reasoning low — более высокий reasoning дороже («+»). GIF — кадры × цена.
function gpt26Cost(v) {
  const px = (v.custom_width > 0 && v.custom_height > 0)
    ? v.custom_width * v.custom_height
    : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
  let best = GPT25_PRICES[0];
  for (const row of GPT25_PRICES) {
    if (Math.abs(row[0] - px) < Math.abs(best[0] - px)) best = row;
  }
  const q = v.quality === "auto" || !v.quality ? "high" : v.quality;
  const per = best[1][q] ?? best[1].high;
  const n = v.num_images || 1;
  if (v.output_format === "gif") return `≈ ${fmt(per * n * (v.frame_count || 9))}+`;
  return `≈ ${fmt(per * n)}${v.reasoning_effort && v.reasoning_effort !== "low" ? "+" : ""}`;
}

const CALCS = {
  Seedance2TextToVideo_fal: (v) => seedanceCost(v, { durMax: 15 }),
  Seedance2ImageToVideo_fal: (v) => seedanceCost(v, { durMax: 15 }),
  Seedance2ReferenceToVideo_fal: (v) => seedanceCost(v, { durMax: 15 }),
  Seedance25Video_fal: (v) => seedance25Cost(v),
  Seedance25Reference_fal: (v) => seedance25Cost(v, { ref: true }),
  Seedance25DraftComplete_fal: (v) => seedance25CompleteCost(v),
  Seedance15ProTextToVideo_fal: (v) => seedanceCost(v, { v15: true, durMax: 12 }),
  Seedance15ProImageToVideo_fal: (v) => seedanceCost(v, { v15: true, durMax: 12 }),
  GPTImage2TextToImage_fal: gptCost,
  GPTImage2Edit_fal: gptCost,
  GPTImage25_fal: gpt25Cost,
  GPTImage26_fal: gpt26Cost,
  NanoBananaEdit_fal: nanoBananaCost,
  QwenImageMax_fal: (v) => {
    // редирект на qwen-image-3: те же тарифы
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    const per = px > 1536 * 1536 ? 0.075 : 0.04;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  IdeogramImage_fal: (v) => {
    const rate = { TURBO: 0.03, BALANCED: 0.06, QUALITY: 0.10 }[v.rendering_speed] ?? 0.06;
    const mp = (v.custom_width > 0 && v.custom_height > 0)
      ? (v.custom_width * v.custom_height) / 1e6 : 1.0;
    let c = rate * mp * (v.num_images || 1);
    if (v.enable_prompt_expansion) c += 0.03;
    return `≈ ${fmt(c)}`;
  },
  SeedreamV5Pro_fal: (v) => {
    const big = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height > 1536 * 1536
      : v.image_size === "auto_2K";
    return `≈ ${fmt((big ? 0.135 : 0.0675) * (v.num_images || 1))}`;
  },
  SeedreamV55_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : ({ auto_1K: 1024 * 1024, "auto_1.5K": 1536 * 1536, auto_2K: 2048 * 2048 }[v.image_size] ?? 1024 * 1024);
    const per = px <= 2601123 ? 0.03 : px <= 4624220 ? 0.0525 : 0.1185;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  Flux31Image_fal: (v) => {
    const table = v.tier === "fast"
      ? { "1k": 0.015, "2k": 0.04, "4k": 0.11 }
      : { "1k": 0.03, "2k": 0.06, "4k": 0.28 };
    return `≈ ${fmt(table[v.resolution] ?? 0.03)}`;
  },
  QwenImage3_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    const per = px > 1536 * 1536 ? 0.075 : 0.04;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  Ideogram46_fal: (v) => {
    // edit определяется по edit_precision=high; обычный edit виджетам не виден
    const big = v.custom_width > 0 && v.custom_height > 0
      && v.custom_width * v.custom_height > 4194304;
    const q = v.quality || "medium";
    let per;
    if (v.edit_precision === "high") per = big ? 0.60 : 0.22;
    else if (q === "high") per = big ? 0.20 : 0.10;
    else if (q === "medium") per = big ? 0.12 : 0.06;
    else if (q === "low") per = big ? 0.06 : 0.03;
    else per = 0.008;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  MAIImage27_fal: (v) => {
    let px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    if (!(v.custom_width > 0 && v.custom_height > 0) && v.resolution === "2K") px *= 4;
    const rate = v.tier === "flash" ? 10 : 34;
    return `≈ ${fmt((px / 1024) * rate / 1e6)}`;
  },
  MinimaxH3Image_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (v.image_size === "auto" ? 2048 * 2048 : (PRESET_PX[v.image_size] || 1024 * 1024));
    const hs = v.tier === "highspeed";
    const per = px <= 1500000 ? (hs ? 0.0353 : 0.0218)
      : px <= 4500000 ? (hs ? 0.0362 : 0.0233)
      : (hs ? 0.136 : 0.0688);
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  Flux2LoraImage_fal: (v) => {
    const presetPx = {
      square_hd: 1024 * 1024, square: 512 * 512,
      landscape_4_3: 1024 * 768, portrait_4_3: 768 * 1024,
      landscape_16_9: 1024 * 576, portrait_16_9: 576 * 1024,
    };
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (presetPx[v.image_size] ?? 1024 * 1024);
    return `≈ ${fmt(0.021 * (px / 1e6) * (v.num_images || 1))}`;
  },
  KlingVideo_fal: (v) => {
    if (v.model !== "2.6 pro") return "";  // тариф 2.1 не фиксирован
    const per = v.generate_audio ? 0.14 : 0.07;
    return `≈ ${fmt(per * parseInt(v.duration || "5", 10))}`;
  },
  Kling4Video_fal: (v) => kling4Cost(v),
  Kling4Reference_fal: (v) => kling4Cost(v, { ref: true }),
  KlingImage4_fal: (v) => {
    const per = { "2K": 0.063, "4K": 0.094, "8K": 0.157 }[v.resolution] ?? 0.063;
    if (v.result_type === "series") {
      const sa = String(v.series_amount || "4").toLowerCase();
      if (sa === "auto") return `≈ ${fmt(per * 2)}–${fmt(per * 10)}`;
      return `≈ ${fmt(per * Math.max(2, Math.min(10, parseInt(sa, 10) || 4)))}`;
    }
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  LTX23Video_fal: (v) => {
    const wh = {
      landscape_16_9: [1024, 576], landscape_4_3: [1024, 768],
      square_hd: [1024, 1024], square: [512, 512],
      portrait_4_3: [768, 1024], portrait_16_9: [576, 1024],
    };
    let w, h;
    if (v.custom_width > 0 && v.custom_height > 0) {
      w = v.custom_width; h = v.custom_height;
    } else if (v.video_size === "auto" || !wh[v.video_size]) {
      w = 1280; h = 720;                       // реальный размер выберет модель
    } else {
      [w, h] = wh[v.video_size];
    }
    const frames = Math.round(((v.num_frames || 121) - 1) / 8) * 8 + 1;
    const rate = String(v.model || "").includes("distilled") ? 0.001205 : 0.001605;
    return `≈ ${fmt(rate * (w * h * frames) / 1e6)}`;
  },
  LTX23ExtendVideo_fal: (v) => {
    const frames = Math.round(((v.num_frames || 121) - 1) / 8) * 8 + 1;
    return `≈ ${fmt(0.001605 * (1280 * 720 * frames) / 1e6)}`;  // по 720p
  },
  MinimaxH3Video_fal: h3Cost,
  MinimaxH3Reference_fal: h3Cost,
  MinimaxH3MaxVideo_fal: h3MaxCost,
  MinimaxH3MaxReference_fal: (v) => h3MaxCost({ ...v, model: "H3 Max" }),
  // обучение: max(100, шагов) × тариф режима
  MinimaxH3LoraTrainer_fal: (v) => {
    const rate = { t2v: 0.005, i2v: 0.01, flf2v: 0.01, ref2va: 0.015 }[v.mode] ?? 0.01;
    return `≈ ${fmt(rate * Math.max(100, v.number_of_steps || 2000))}`;
  },
  // длину видео JS не знает — показываем тариф за секунду
  // длину видео JS не знает — показываем тариф
  TopazFrameInterpolation_fal: (v) =>
    v.model === "Aion" ? "$0.0017/кадр (4K $0.0057)" : "$0.001/кадр (4K $0.002)",
  FrameInterpolationFILM_fal: () => "$0.0013/с вычислений",
  TopazSDRtoHDR_fal: () => "$0.24/с (4K $0.51)",
  Fibo2Edit_fal: () => "$0.04",
  // плановые цены fal по мегапикселям выхода; auto — размер референса
  Flux3KleinEdit_fal: (v) => {
    let mp;
    if (v.custom_width > 0 && v.custom_height > 0) mp = (v.custom_width * v.custom_height) / 1e6;
    else if (v.image_size && v.image_size !== "auto") mp = (PRESET_PX[v.image_size] || 1048576) / 1e6;
    else return `≈ $0.009–0.014 ×${v.num_images || 1}`;
    const per = mp <= 0.6 ? 0.008 : mp <= 1.1 ? 0.009 : mp <= 2.4 ? 0.011 : mp <= 4.3 ? 0.014 : 0.036;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  // длину видео JS не знает — показываем тариф за секунду
  MinimaxH3MaxReframe_fal: (v) =>
    v.resolution === "1080p" ? "от $0.08/с" : `${fmt(v.resolution === "480p" ? 0.05 : 0.08)}/с`,
  MinimaxH3MaxExtend_fal: (v) => {
    const turbo = /turbo/i.test(String(v.model || ""));
    const rate = ({ "480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.32 }[v.resolution] ?? 0.08) / (turbo ? 2 : 1);
    return `≈ ${fmt(rate * (v.duration || 5))}`;
  },
  MinimaxH3MaxInsert_fal: (v) => `≈ ${fmt((v.resolution === "480p" ? 0.05 : 0.06) * (v.duration || 5))}`,
  MinimaxH3Max3DToVideo_fal: (v) => `${fmt({ "480P": 0.05, "768P": 0.08, "1080P": 0.16 }[v.resolution] ?? 0.08)}/с, мин 5 с`,
  MinimaxH3MaxRecast_fal: (v) => `${fmt(v.resolution === "768P" ? 0.30 : 0.45)}/с`,
  MinimaxH3MaxRelight_fal: (v) => {
    const rate = { "480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.32 }[v.resolution] ?? 0.08;
    return `${fmt(rate)}/с`;
  },
  // Wan 3.0: $ за секунду по разрешению; 0 = умная длительность (оценка по 8 с)
  Wan30Video_fal: (v) => {
    const rate = { "480p": 0.05, "720p": 0.10, "1080p": 0.20 }[v.resolution] ?? 0.10;
    const secs = v.duration > 0 ? v.duration : 8;
    return `≈ ${fmt(rate * secs)}${v.duration > 0 ? "" : "+"}`;
  },
  // Happy Wan: $/с по разрешению, prime дороже
  HappyWanVideo_fal: (v) => {
    const rate = v.tier === "prime"
      ? { "480p": 0.068, "720p": 0.14, "1080p": 0.28 }
      : { "480p": 0.05, "720p": 0.10, "1080p": 0.20 };
    const secs = v.duration > 0 ? v.duration : 5;
    return `≈ ${fmt((rate[v.resolution] ?? 0.10) * secs)}${v.duration > 0 ? "" : "+"}`;
  },
  NanoBanana3_fal: (v) => {
    const per = { "1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002 }[v.resolution] ?? 0.0395;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  Flux3KleinGenerate_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    const per = px > 2100000 ? 0.036 : px > 1200000 ? 0.014 : px > 620000 ? 0.011 : 0.009;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  BirefNetV2_fal: () => `≈ ${fmt(0.0006 * 3)}–${fmt(0.0006 * 8)}`,
  ImageOutpaint_fal: (v) => {
    const w = 1024 + (v.expand_left || 0) + (v.expand_right || 0);
    const h = 1024 + (v.expand_top || 0) + (v.expand_bottom || 0);
    return `≈ ${fmt(0.035 * (w * h) / 1e6)}`;
  },
  RecraftCrispUpscale_fal: () => "$0.004",
  Flux2Klein9B_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    return `≈ ${fmt(0.009 * px / 1e6 * (v.num_images || 1))}+`;
  },
  ZImageTurbo_fal: (v) => {
    const px = (v.custom_width > 0 && v.custom_height > 0)
      ? v.custom_width * v.custom_height
      : (GPT_PRESET_PX[v.image_size] || 1024 * 1024);
    let c = 0.005 * px / 1e6 * (v.num_images || 1);
    if (v.enable_prompt_expansion) c += 0.0025;
    return `≈ ${fmt(c)}`;
  },
  // Happy Wan: $/с по разрешению; у edit/extend вход считается ×0.6
  HappyWanVideo_fal: (v) => {
    const table = v.tier === "prime"
      ? { "480p": 0.068, "720p": 0.14, "1080p": 0.28 }
      : { "480p": 0.05, "720p": 0.10, "1080p": 0.20 };
    const per = table[v.resolution] ?? 0.10;
    const secs = v.duration > 0 ? v.duration : 5;
    const inputTail = (v.task === "edit" || v.task === "extend"
      || v.task === "reference") ? "+" : "";
    return `≈ ${fmt(per * secs)}${inputTail}`;
  },
  Veo31Video_fal: (v) => {
    const table = v.resolution === "4k" ? [0.40, 0.60] : [0.20, 0.40];
    const per = v.generate_audio ? table[1] : table[0];
    return `≈ ${fmt(per * parseInt(String(v.duration || "8s"), 10))}`;
  },
  GeminiOmniVideo_fal: (v) => {
    const rate = { "360p": 0.0273, "720p": 0.0819, "1080p": 0.1229, "4k": 0.2457 }[v.resolution] ?? 0.0819;
    return `≈ ${fmt(rate * (v.duration || 8))}`;
  },
  Flux3MaxVideo_fal: (v) => {
    const rate = { "720p": 0.17, "1080p": 0.29, "2K": 0.40, "4K": 0.80 }[v.resolution] ?? 0.17;
    return `≈ ${fmt(rate * parseInt(v.duration || "5", 10))}`;
  },
  KlingO3Video_fal: (v) => {
    const table = v.tier === "pro" ? [0.112, 0.168] : [0.084, 0.112];
    const per = v.generate_audio ? table[1] : table[0];
    return `≈ ${fmt(per * parseInt(v.duration || "5", 10))}`;
  },
  PixVerseV6Video_fal: (v) => {
    const table = { "360p": [0.054, 0.081], "540p": [0.081, 0.099],
                    "720p": [0.099, 0.135], "1080p": [0.198, 0.252] }[v.resolution] ?? [0.099, 0.135];
    const per = v.generate_audio_switch ? table[1] : table[0];
    return `≈ ${fmt(per * (v.duration || 5))}`;
  },
  // FLUX 3.1 Video: $/с по разрешению и режиму; без референсов дешевле
  Flux31Video_fal: (v) => {
    const table = v.tier === "fast"
      ? { "720p": [0.10, 0.11], "1080p": [0.20, 0.21], "1440p": [0.26, 0.28], "2160p": [0.39, 0.42] }
      : { "720p": [0.12, 0.13], "1080p": [0.22, 0.23], "1440p": [0.28, 0.30], "2160p": [0.41, 0.44] };
    const pair = table[v.resolution] ?? table["720p"];
    const secs = v.duration === "auto" ? 8 : parseInt(v.duration, 10);
    return `≈ ${fmt(pair[0] * secs)}${v.duration === "auto" ? "+" : ""}`;
  },
  NanoBanana3Upsample_fal: (v) => {
    const per = { "2K": 0.0593, "4K": 0.1334, "8K": 0.4002 }[v.resolution] ?? 0.0593;
    return `≈ ${fmt(per)}+ × кадров`;
  },
  NanoBanana3Segment_fal: (v) => {
    const per = { "1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002 }[v.resolution] ?? 0.0593;
    return `≈ ${fmt(per)}+`;
  },
  NanoBanana3Layers_fal: (v) => {
    const per = { "1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002 }[v.resolution] ?? 0.0593;
    return `≈ ${fmt(per)}${v.mode === "svg" ? "" : " × слоёв"}`;
  },
  NanoBanana3Perception_fal: (v) => {
    const per = { "1K": 0.0395, "2K": 0.0593, "4K": 0.1334, "8K": 0.4002 }[v.resolution] ?? 0.0593;
    return `≈ ${fmt(per)}+`;
  },
  SeedreamV55Layerize_fal: (v) => {
    const per = v.image_size === "auto_2K" ? 0.0405 : 0.03;
    return `≈ ${fmt(per)}/слой + $0.012`;
  },
  Ideogram45_fal: (v) => {
    const q = v.quality || "medium";
    const per = { low: 0.03, medium: 0.06, high: 0.10 }[q] ?? 0.06;
    return `≈ ${fmt(per * (v.num_images || 1))}`;
  },
  // аудио-модели: цена зависит от длины аудио, JS её не видит — даём тариф
  OmniHumanV2_fal: () => "$0.105/с (по длине аудио)",
  MinimaxH3MaxLipSync_fal: (v) => {
    const rate = { "480P": 0.05, "768P": 0.08, "1080P": 0.16, "2K": 0.16 }[v.resolution] ?? 0.08;
    return `${fmt(rate)}/с (по длине аудио)`;
  },
  ViduQ4Reference_fal: (v) => {
    const rate = { "540p": 0.045, "720p": 0.095, "1080p": 0.12, "2K": 0.19, "4K": 0.39 }[v.resolution] ?? 0.095;
    return `≈ ${fmt(rate * (v.duration || 5))}`;
  },
  HeyGenVideoReference_fal: (v) => {
    const rate = { "480p": 0.025, "768p": 0.05, "1080p": 0.08, "2k": 0.095 }[v.resolution] ?? 0.05;
    return `≈ ${fmt(rate * (v.duration || 5))}`;
  },
};

// Стартовый размер нод с длинным промптом: многострочные виджеты в ComfyUI
// делят между собой свободную высоту ноды, поэтому чем выше нода — тем больше
// поля промпта. Применяется только при создании, сохранённые размеры не трогаем.
const DEFAULT_SIZE = {
  MinimaxH3Reference_fal: [520, 900],
  MinimaxH3MaxReference_fal: [520, 900],
  MinimaxH3MaxVideo_fal: [480, 620],
  MinimaxH3Video_fal: [480, 620],
  LTX23Video_fal: [480, 620],
  Seedance2ReferenceToVideo_fal: [520, 880],
  Seedance25Reference_fal: [520, 960],
  Kling4Reference_fal: [520, 920],
};

app.registerExtension({
  name: "fal.seedance.nodeSize",
  beforeRegisterNodeDef(nodeType, nodeData) {
    const size = DEFAULT_SIZE[nodeData.name];
    if (!size) return;
    const orig = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      orig?.apply(this, arguments);
      const cur = this.size || [0, 0];
      this.setSize([Math.max(cur[0], size[0]), Math.max(cur[1], size[1])]);
    };
  },
});

app.registerExtension({
  name: "fal.seedance.costEstimate",
  beforeRegisterNodeDef(nodeType, nodeData) {
    const calc = CALCS[nodeData.name];
    if (!calc) return;
    const origDraw = nodeType.prototype.onDrawForeground;
    nodeType.prototype.onDrawForeground = function (ctx) {
      origDraw?.apply(this, arguments);
      if (this.flags.collapsed) return;
      let text;
      try {
        text = calc(widgetValues(this));
      } catch (e) {
        return;
      }
      ctx.save();
      ctx.font = "bold 12px Arial";
      ctx.fillStyle = "#8f8";
      ctx.textAlign = "right";
      // в правой части заголовка ноды
      ctx.fillText(text, this.size[0] - 12, -9);
      ctx.restore();
    };
  },
});
