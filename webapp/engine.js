/* engine.js — lógica de negocio para la Plataforma de Google Ads.
   Puerto a JS de analysis.py / negative_keywords.py / copy_generator.py.
   Sin dependencias de UI — solo transforma datos. */

// ---------------------------------------------------------------------------
// Utilidades generales
// ---------------------------------------------------------------------------

export function detectDelimiter(sampleLine) {
  const counts = {
    ",": (sampleLine.match(/,/g) || []).length,
    "\t": (sampleLine.match(/\t/g) || []).length,
    ";": (sampleLine.match(/;/g) || []).length,
  };
  return Object.entries(counts).sort((a, b) => b[1] - a[1])[0][0];
}

export function parseDelimited(text, delimiter) {
  // Parser simple con soporte de comillas dobles.
  const lines = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  const rows = [];
  for (const line of lines) {
    if (line === "") continue;
    const cells = [];
    let cur = "";
    let inQuotes = false;
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (inQuotes) {
        if (ch === '"') {
          if (line[i + 1] === '"') { cur += '"'; i++; }
          else inQuotes = false;
        } else cur += ch;
      } else {
        if (ch === '"') inQuotes = true;
        else if (ch === delimiter) { cells.push(cur); cur = ""; }
        else cur += ch;
      }
    }
    cells.push(cur);
    rows.push(cells);
  }
  return rows;
}

export function textToTable(text) {
  const firstLine = text.split(/\r?\n/).find((l) => l.trim() !== "") || "";
  const delimiter = detectDelimiter(firstLine);
  const rows = parseDelimited(text, delimiter);
  if (rows.length === 0) return { headers: [], records: [] };
  const headers = rows[0].map((h) => h.trim());
  const records = rows.slice(1).map((r) => {
    const obj = {};
    headers.forEach((h, i) => { obj[h] = r[i] !== undefined ? r[i] : ""; });
    return obj;
  });
  return { headers, records };
}

export function toNumber(raw) {
  if (raw === null || raw === undefined) return NaN;
  if (typeof raw === "number") return raw;
  // Google Ads a veces reporta valores muy bajos como "< 10%" en vez de un
  // número exacto (visto en impr. perdidas de Búsqueda) — se toma el número
  // que acompaña al símbolo como aproximación en vez de descartar el dato.
  const cleaned = String(raw).replace(/%/g, "").replace(/\$/g, "").replace(/,/g, "").replace(/[<>]/g, "").trim();
  if (cleaned === "" || cleaned === "--") return NaN;
  const n = parseFloat(cleaned);
  return Number.isNaN(n) ? NaN : n;
}

function findColumn(headers, candidates) {
  for (const c of candidates) if (headers.includes(c)) return c;
  return null;
}

// Gancho opcional para traducir los textos de cada celda (idioma inglés); sin él, el CSV sale como se arma.
let csvCellTransform = null;
export function setCsvCellTransform(fn) { csvCellTransform = fn; }

export function downloadCsv(filename, rows) {
  const csv = rows.map((r) => r.map((v) => {
    const s = String(csvCellTransform && typeof v === "string" ? csvCellTransform(v) : (v ?? ""));
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  }).join(",")).join("\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click(); document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

// ---------------------------------------------------------------------------
// Función 1 — Análisis de rendimiento
// ---------------------------------------------------------------------------

const COLUMN_ALIASES = {
  campaign: ["Campaign", "Campaña"],
  status: ["Campaign status", "Estado de la campaña"],
  budget: ["Budget", "Presupuesto"],
  impressions: ["Impr.", "Impressions", "Impr"],
  clicks: ["Clicks", "Clics"],
  ctr: ["CTR"],
  avg_cpc: ["Avg. CPC", "CPC prom.", "CPC promedio"],
  cost: ["Cost", "Costo"],
  conversions: ["Conversions", "Conversiones"],
  cost_per_conv: ["Cost / conv.", "Costo/conv.", "Costo / conv."],
  conv_rate: ["Conv. rate", "Tasa de conv."],
  conv_value: ["Conv. value", "Valor de conv.", "Conversion value", "Total conv. value"],
  lost_is_budget: ["Search Lost IS (budget)", "IS perdido por presupuesto (búsqueda)", "Search lost IS (budget)", "% impr. perdidas de la Búsqueda (presupuesto)"],
  lost_is_rank: ["Search Lost IS (rank)", "IS perdido por ranking (búsqueda)", "Search lost IS (rank)", "% impr. perdidas de la Búsqueda (ranking)"],
  impr_share: ["Search Impr. Share", "Impr. Share", "Porcentaje de impr. de búsqueda"],
  campaign_type: ["Campaign type", "Tipo de campaña"],
  // Columna "CPA" del export nativo: en los reportes con métricas de
  // adquisición de clientes nuevos, Google Ads la trae en % (no en $) —
  // es distinta de "Costo/conv." (cost_per_conv, sí en $), que es la que
  // usa el CPA en dólares que ya calcula la app. Se muestra aparte, tal
  // cual viene en el archivo, sin reemplazar el CPA en $.
  cpa_file_pct: ["CPA"],
  bid_strategy: ["Bid Strategy Type", "Bid Strategy", "Tipo de estrategia de oferta"],
};

export const CTR_THRESHOLDS_BY_TYPE = {
  search_brand: 0.20,
  search_generic: 0.08,
  display: 0.01,
  performance_max: 0.03,
};
export const DEFAULT_CAMPAIGN_TYPE = "search_generic";

export const CAMPAIGN_TYPE_LABELS = {
  search_brand: "Search (marca)",
  search_generic: "Search (genérica)",
  display: "Display",
  performance_max: "Performance Max",
  demand_gen: "Demand Gen",
};

// CPA % = gasto ÷ valor de conversión de la campaña — óptimo por tipo,
// definido por cesar (2026-07-28) para reemplazar la alerta de "CPA alto"
// que antes comparaba el CPA en $ contra el promedio simple de la cuenta.
export const CPA_PCT_THRESHOLDS_BY_TYPE = {
  search_brand: 0.11,
  performance_max: 0.20,
  demand_gen: 0.30,
  display: 0.30,
  search_generic: 0.30,
};

const CAMPAIGN_TYPE_ALIASES = {
  search: "search", "búsqueda": "search", busqueda: "search",
  display: "display", "red de display": "display",
  "performance max": "performance_max", "performance max campaigns": "performance_max",
  "máximo rendimiento": "performance_max", "maximo rendimiento": "performance_max",
  "demand gen": "demand_gen", "demand gen campaigns": "demand_gen", discovery: "demand_gen",
};
const DEFAULT_BASE_TYPE = "search";

export const DEFAULT_BRAND_KEYWORDS = ["marca", "brand", "branded", "brnd"];

const THRESHOLDS = {
  lost_is_budget_high: 0.10,
  lost_is_rank_high: 0.10,
  min_cost_to_flag: 0.0,
};

function normalizeBaseType(raw) {
  if (raw === null || raw === undefined || raw === "") return DEFAULT_BASE_TYPE;
  const key = String(raw).trim().toLowerCase();
  return CAMPAIGN_TYPE_ALIASES[key] || DEFAULT_BASE_TYPE;
}

function refineSearchType(name, brandKeywords) {
  const lower = String(name).toLowerCase();
  if (brandKeywords.some((kw) => kw && lower.includes(kw.toLowerCase()))) return "search_brand";
  return "search_generic";
}

export const CAMPAIGN_NUMERIC_FIELDS = ["budget", "impressions", "clicks", "ctr", "avg_cpc", "cost", "conversions", "cost_per_conv", "conv_rate", "lost_is_budget", "lost_is_rank", "cpa_file_pct", "conv_value", "impr_share"];

// Campos que en el export CSV nativo de Google Ads vienen como porcentaje
// ("8.5%") y hay que pasar a fracción (0.085) — ver toNumber(). Los mismos
// campos, cuando vienen de la API directa (google_ads_client.py), ya llegan
// como fracción, así que loadCampaignReportFromApi no repite esta división.
const PERCENT_FIELDS = ["ctr", "conv_rate", "lost_is_budget", "lost_is_rank", "cpa_file_pct", "impr_share"];

// Clasifica una campaña en search_brand / search_generic / display /
// performance_max a partir del tipo crudo (columna "Campaign type" del CSV,
// o el advertising_channel_type que devuelve la API) y el nombre — mismo
// criterio para ambas fuentes de datos, para que el resto del análisis
// (umbrales de CTR, recomendaciones) se comporte igual sin importar de
// dónde vino la fila.
export function deriveCampaignType(rawType, campaignName, brandKeywords) {
  const bk = brandKeywords && brandKeywords.length ? brandKeywords : DEFAULT_BRAND_KEYWORDS;
  const base = rawType ? normalizeBaseType(rawType) : DEFAULT_BASE_TYPE;
  return base === "search" ? refineSearchType(campaignName, bk) : base;
}

export function loadCampaignReport(text, brandKeywords) {
  // El export nativo de campañas de Google Ads trae 2-3 líneas de título
  // (nombre del informe, cuenta, rango de fechas) antes del encabezado real
  // — igual que el export de "Términos de búsqueda". Se busca esa fila entre
  // las primeras antes de asumir que la línea 1 ya es el encabezado.
  let parsed = locateHeaderAndParse(text, COLUMN_ALIASES.campaign);
  if (!parsed) parsed = textToTable(text);
  const { headers, records } = parsed;
  const campaignCol = findColumn(headers, COLUMN_ALIASES.campaign);
  if (!campaignCol) {
    throw new Error('No se encontró una columna de campaña reconocible. Revisa que el archivo sea un export de campañas de Google Ads.');
  }
  // El export nativo de Google Ads agrega, al final del archivo, una fila de
  // total general ("Total: Campañas") y además un subtotal por cada tipo de
  // campaña presente ("Total: Cuenta", "Total: Búsqueda", "Total: Máximo
  // rendimiento", etc.). La etiqueta "Total: ..." no siempre cae en la
  // columna "Campaña" — la fila "Total: Campañas" real la trae en la columna
  // "Estado de la campaña", y deja "--" en "Campaña" (no vacío, no contiene
  // "total"), así que ese filtro por sí solo dejaba pasar esa fila como si
  // fuera una campaña real y duplicaba cada métrica del resumen. Ahora se
  // descarta la fila si CUALQUIER columna empieza con "Total:".
  const isTotalRow = (r) => Object.values(r).some((v) => /^\s*total\s*:/i.test(String(v ?? "")));
  const filtered = records.filter((r) => {
    const v = r[campaignCol];
    return v !== undefined && v !== "" && v !== "--" && !isTotalRow(r);
  });

  const typeCol = findColumn(headers, COLUMN_ALIASES.campaign_type);
  const statusCol = findColumn(headers, COLUMN_ALIASES.status);
  const bidStrategyCol = findColumn(headers, COLUMN_ALIASES.bid_strategy);

  const rows = filtered.map((r) => {
    const row = { campaign: String(r[campaignCol]) };
    for (const field of CAMPAIGN_NUMERIC_FIELDS) {
      const col = findColumn(headers, COLUMN_ALIASES[field]);
      let v = col ? toNumber(r[col]) : NaN;
      if (PERCENT_FIELDS.includes(field) && !Number.isNaN(v)) v = v / 100;
      row[field] = v;
    }
    row.status = statusCol ? String(r[statusCol]) : "N/D";
    row.bid_strategy = bidStrategyCol ? String(r[bidStrategyCol]) : "N/D";
    row.campaign_type = deriveCampaignType(typeCol ? r[typeCol] : null, row.campaign, brandKeywords);
    row.has_type_column = !!typeCol;
    return row;
  });

  return rows;
}

// Misma forma de fila que loadCampaignReport, pero a partir de filas que ya
// vienen estructuradas de la API de Google Ads (server.py → /api/google-ads/
// campaigns), en vez de parsear texto CSV. Los valores de porcentaje/ratio
// ya llegan como fracción (0-1) desde la API, así que no se dividen por 100
// aquí — a diferencia del CSV, que los trae como "8.5%".
export function loadCampaignReportFromApi(apiRows, brandKeywords) {
  return (apiRows || []).map((r) => {
    const row = { campaign: String(r.campaign || "(sin nombre)") };
    for (const field of CAMPAIGN_NUMERIC_FIELDS) {
      const v = r[field];
      row[field] = (v === null || v === undefined) ? NaN : Number(v);
    }
    row.status = r.status || "N/D";
    row.bid_strategy = r.bid_strategy || "N/D";
    row.campaign_type = deriveCampaignType(r.channel_type_raw, row.campaign, brandKeywords);
    row.has_type_column = true;
    return row;
  });
}

export function computeMetrics(rows) {
  const totalCost = rows.reduce((s, r) => s + (Number.isNaN(r.cost) ? 0 : r.cost), 0);
  return rows.map((r) => {
    const row = { ...r };
    row.cpa = !Number.isNaN(row.cost_per_conv) ? row.cost_per_conv
      : (row.conversions > 0 ? row.cost / row.conversions : NaN);
    if (Number.isNaN(row.ctr) && row.impressions > 0) row.ctr = row.clicks / row.impressions;
    row.share_of_spend = totalCost > 0 ? (Number.isNaN(row.cost) ? 0 : row.cost) / totalCost : 0;
    row.roas = !Number.isNaN(row.conv_value) && row.cost > 0 ? row.conv_value / row.cost : NaN;
    row.cpa_pct = !Number.isNaN(row.conv_value) && row.conv_value > 0 ? row.cost / row.conv_value : NaN;
    return row;
  });
}

export function summarize(rows) {
  const totalCost = rows.reduce((s, r) => s + (Number.isNaN(r.cost) ? 0 : r.cost), 0);
  const totalConversions = rows.reduce((s, r) => s + (Number.isNaN(r.conversions) ? 0 : r.conversions), 0);
  const avgCpaWeighted = totalConversions > 0 ? totalCost / totalConversions : null;
  const validCpa = rows.map((r) => r.cpa).filter((v) => !Number.isNaN(v));
  const avgCpaSimple = validCpa.length ? validCpa.reduce((a, b) => a + b, 0) / validCpa.length : null;
  // ROAS de cuenta = valor de conversión total ÷ gasto total (ponderado, no
  // el promedio de los ROAS por campaña) — mismo criterio que el CPA
  // ponderado. Solo se calcula si el archivo trae la columna "Valor de
  // conv."; si no, queda en null y la pantalla muestra "N/D".
  const hasConvValue = rows.some((r) => !Number.isNaN(r.conv_value));
  const totalConvValue = rows.reduce((s, r) => s + (Number.isNaN(r.conv_value) ? 0 : r.conv_value), 0);
  const roas = hasConvValue && totalCost > 0 ? totalConvValue / totalCost : null;
  // CPA % = gasto ÷ valor de conversión — el inverso de ROAS, expresado
  // como "qué porcentaje de lo vendido se fue en gasto publicitario" (a
  // veces llamado "costo sobre venta"). Distinto de cpa_file_pct, que es la
  // columna "CPA" tal cual la trae el export nativo de Google Ads.
  const cpaPct = hasConvValue && totalConvValue > 0 ? totalCost / totalConvValue : null;
  return {
    total_cost: totalCost,
    total_conversions: totalConversions,
    total_conv_value: hasConvValue ? totalConvValue : null,
    avg_cpa_weighted: avgCpaWeighted,
    avg_cpa_simple: avgCpaSimple,
    campanas_analizadas: rows.length,
    campanas_con_gasto: rows.filter((r) => r.cost > 0).length,
    roas,
    cpa_pct: cpaPct,
  };
}

export function generateRecommendations(rows) {
  const recs = [];

  for (const row of rows) {
    const cost = Number.isNaN(row.cost) ? 0 : row.cost;
    if (cost < THRESHOLDS.min_cost_to_flag) continue;

    const campaignType = row.campaign_type || DEFAULT_CAMPAIGN_TYPE;
    const typeLabel = CAMPAIGN_TYPE_LABELS[campaignType] || campaignType;

    // CPA % = gasto ÷ valor de conversión, contra el óptimo por tipo de
    // campaña (ver CPA_PCT_THRESHOLDS_BY_TYPE) — reemplaza la alerta
    // anterior, que comparaba el CPA en $ contra el promedio simple de la
    // cuenta sin distinguir tipo de campaña. Si el archivo no trae "Valor
    // de conv.", no se puede calcular y esta campaña no se evalúa (no hay
    // forma honesta de estimarlo sin ese dato).
    const cpaPctThreshold = CPA_PCT_THRESHOLDS_BY_TYPE[campaignType] ?? CPA_PCT_THRESHOLDS_BY_TYPE[DEFAULT_CAMPAIGN_TYPE];
    const cpaPct = !Number.isNaN(row.cost) && !Number.isNaN(row.conv_value) && row.conv_value > 0 ? row.cost / row.conv_value : NaN;
    if (!Number.isNaN(cpaPct) && cpaPct > cpaPctThreshold) {
      recs.push({
        campaign: row.campaign, categoria: "CPA",
        hallazgo: `CPA de ${(cpaPct * 100).toFixed(1)}% del valor de conversión, por arriba del óptimo para ${typeLabel} (${(cpaPctThreshold * 100).toFixed(0)}%).`,
        recomendacion: "Revisar las palabras clave/segmentos de mayor gasto de esta campaña; pausar o bajar puja en las que no conviertan.",
        impacto_gasto: row.share_of_spend,
      });
    }
    if (!Number.isNaN(row.lost_is_budget) && row.lost_is_budget > THRESHOLDS.lost_is_budget_high) {
      recs.push({
        campaign: row.campaign, categoria: "Presupuesto",
        hallazgo: `Está perdiendo ${(row.lost_is_budget * 100).toFixed(0)}% de impression share por presupuesto limitado.`,
        recomendacion: "Si el CPA es sano, subir presupuesto — se está dejando de mostrar por falta de fondos, no por relevancia.",
        impacto_gasto: row.share_of_spend,
      });
    }
    const ctrThreshold = CTR_THRESHOLDS_BY_TYPE[campaignType] ?? CTR_THRESHOLDS_BY_TYPE[DEFAULT_CAMPAIGN_TYPE];
    if (!Number.isNaN(row.ctr) && row.ctr < ctrThreshold) {
      recs.push({
        campaign: row.campaign, categoria: "Relevancia (CTR)",
        hallazgo: `CTR de ${(row.ctr * 100).toFixed(2)}%, por debajo del mínimo saludable para ${typeLabel} (${(ctrThreshold * 100).toFixed(0)}%).`,
        recomendacion: "Revisar relevancia de anuncios y palabras clave; probar nuevo copy o ajustar tipos de concordancia.",
        impacto_gasto: row.share_of_spend,
      });
    }
    if (!Number.isNaN(row.lost_is_rank) && row.lost_is_rank > THRESHOLDS.lost_is_rank_high) {
      recs.push({
        campaign: row.campaign, categoria: "Ranking / Quality Score",
        hallazgo: `Está perdiendo ${(row.lost_is_rank * 100).toFixed(0)}% de impression share por ranking (calidad o puja).`,
        recomendacion: "Revisar Quality Score a nivel keyword y considerar subir puja solo si la relevancia del anuncio ya es buena.",
        impacto_gasto: row.share_of_spend,
      });
    }
  }
  recs.sort((a, b) => b.impacto_gasto - a.impacto_gasto);
  return recs;
}

// ---------------------------------------------------------------------------
// Comparativa de periodos — mismo export de campañas (Función 1), pero de
// dos rangos de fecha distintos, para ver tendencia en vez de solo la foto
// de un momento.
// ---------------------------------------------------------------------------

const TREND_THRESHOLDS = {
  cpa_up_pct: 0.20,
  ctr_down_pct: -0.20,
  conversions_down_pct: -0.20,
  cost_up_no_conv_pct: 0.30,
};

function pctChange(before, after) {
  if (before === null || before === undefined || Number.isNaN(before)) return null;
  if (after === null || after === undefined || Number.isNaN(after)) return null;
  if (before === 0) return null; // evita división por cero / % engañoso al partir de 0
  return (after - before) / before;
}

// Empareja campañas por nombre entre los dos archivos. Campañas que solo
// existen en uno de los dos periodos (nuevas, pausadas, renombradas) se
// listan aparte en vez de forzarlas a una comparación sin sentido.
export function compareCampaignPeriods(currentRows, previousRows) {
  const prevByName = new Map(previousRows.map((r) => [r.campaign, r]));
  const currByName = new Map(currentRows.map((r) => [r.campaign, r]));
  const allNames = new Set([...prevByName.keys(), ...currByName.keys()]);
  const matched = [];
  const onlyCurrent = [];
  const onlyPrevious = [];
  for (const name of allNames) {
    const curr = currByName.get(name);
    const prev = prevByName.get(name);
    if (curr && prev) {
      matched.push({
        campaign: name,
        current: curr,
        previous: prev,
        delta_cost: pctChange(prev.cost, curr.cost),
        delta_cpa: pctChange(prev.cpa, curr.cpa),
        delta_cpa_pct: pctChange(prev.cpa_pct, curr.cpa_pct),
        delta_ctr: pctChange(prev.ctr, curr.ctr),
        delta_conversions: pctChange(prev.conversions, curr.conversions),
        delta_roas: pctChange(prev.roas, curr.roas),
      });
    } else if (curr) {
      onlyCurrent.push(curr);
    } else if (prev) {
      onlyPrevious.push(prev);
    }
  }
  matched.sort((a, b) => (Number.isNaN(b.current.cost) ? 0 : b.current.cost) - (Number.isNaN(a.current.cost) ? 0 : a.current.cost));
  return { matched, onlyCurrent, onlyPrevious };
}

// Comparación de los totales de cuenta entre ambos periodos (para las
// tarjetas de resumen) — reusa summarize() de cada archivo por separado.
export function compareSummaries(currentSummary, previousSummary) {
  return {
    delta_cost: pctChange(previousSummary.total_cost, currentSummary.total_cost),
    delta_conversions: pctChange(previousSummary.total_conversions, currentSummary.total_conversions),
    delta_cpa: pctChange(previousSummary.avg_cpa_weighted, currentSummary.avg_cpa_weighted),
    delta_cpa_pct: pctChange(previousSummary.cpa_pct, currentSummary.cpa_pct),
    delta_roas: pctChange(previousSummary.roas, currentSummary.roas),
    delta_conv_value: pctChange(previousSummary.total_conv_value, currentSummary.total_conv_value),
  };
}

// Recomendaciones basadas en tendencia (no en umbral fijo) — una campaña
// puede seguir "sana" según los umbrales de la Función 1 y aun así estar
// empeorando rápido; esto la detecta antes de que cruce ese umbral.
export function generateTrendRecommendations(matched) {
  const recs = [];
  const totalCurrentCost = matched.reduce((s, m) => s + (Number.isNaN(m.current.cost) ? 0 : m.current.cost), 0);
  for (const m of matched) {
    const impacto = totalCurrentCost > 0 ? (Number.isNaN(m.current.cost) ? 0 : m.current.cost) / totalCurrentCost : 0;
    if (m.delta_cpa != null && m.delta_cpa > TREND_THRESHOLDS.cpa_up_pct) {
      recs.push({
        campaign: m.campaign, categoria: "CPA",
        hallazgo: `CPA subió ${(m.delta_cpa * 100).toFixed(0)}% vs. el periodo anterior ($${m.previous.cpa.toFixed(2)} → $${m.current.cpa.toFixed(2)}).`,
        recomendacion: "Revisar qué cambió en esta campaña (pujas, presupuesto, competencia) antes de que se acumule más gasto ineficiente.",
        impacto_gasto: impacto,
      });
    }
    if (m.delta_ctr != null && m.delta_ctr < TREND_THRESHOLDS.ctr_down_pct) {
      recs.push({
        campaign: m.campaign, categoria: "Relevancia (CTR)",
        hallazgo: `CTR bajó ${Math.abs(m.delta_ctr * 100).toFixed(0)}% vs. el periodo anterior (${(m.previous.ctr * 100).toFixed(2)}% → ${(m.current.ctr * 100).toFixed(2)}%).`,
        recomendacion: "Revisar fatiga de anuncios — probar copy nuevo o refrescar creatividades.",
        impacto_gasto: impacto,
      });
    }
    if (m.delta_conversions != null && m.delta_conversions < TREND_THRESHOLDS.conversions_down_pct) {
      recs.push({
        campaign: m.campaign, categoria: "Conversiones",
        hallazgo: `Conversiones cayeron ${Math.abs(m.delta_conversions * 100).toFixed(0)}% vs. el periodo anterior (${m.previous.conversions.toFixed(1)} → ${m.current.conversions.toFixed(1)}).`,
        recomendacion: "Revisar si hubo un cambio en landing page, oferta o tracking de conversiones.",
        impacto_gasto: impacto,
      });
    }
    if (m.delta_cost != null && m.delta_cost > TREND_THRESHOLDS.cost_up_no_conv_pct && (m.delta_conversions == null || m.delta_conversions <= 0)) {
      recs.push({
        campaign: m.campaign, categoria: "Presupuesto",
        hallazgo: `Gasto subió ${(m.delta_cost * 100).toFixed(0)}% vs. el periodo anterior sin que las conversiones acompañaran.`,
        recomendacion: "Confirmar que el aumento de presupuesto está generando resultados proporcionales antes de seguir invirtiendo.",
        impacto_gasto: impacto,
      });
    }
  }
  recs.sort((a, b) => b.impacto_gasto - a.impacto_gasto);
  return recs;
}

// ---------------------------------------------------------------------------
// Oportunidad de ingresos — mismo export de campañas (Función 1). Estima
// cuántos ingresos adicionales se habrían generado en las campañas
// limitadas por presupuesto si no lo hubieran estado, asumiendo la misma
// tasa de conversión y el mismo Ad Auction Win Rate que ya tiene cada
// campaña — no es una predicción, es un análisis retrospectivo.
//
// Metodología tomada de una referencia externa que trajo cesar (infografía
// "The Catalyst Tool"), verificada número por número contra su ejemplo:
// Total Queries = Impresiones / Search Impr. Share
// Available Queries = Total Queries × (1 − Search Lost IS Budget)
// Ad Auction Win Rate = Impresiones / Available Queries
// Escenario sin límite de presupuesto (Search Lost IS Budget = 0%):
//   Potential Impressions = Ad Auction Win Rate × Total Queries
//   Potential Clicks = Potential Impressions × CTR (mismo CTR real)
//   Potential Conversions = Potential Clicks × Conv. rate (mismo real)
//   Avg. Basket Size = Valor de conv. ÷ Conversiones (real)
//   Potential Conv. Value = Potential Conversions × Avg. Basket Size
// Ingresos perdidos = Potential Conv. Value − Valor de conv. real
// Presupuesto extra a invertir = Ingresos perdidos ÷ ROAS promedio del
// conjunto de campañas seleccionado (no el ROAS de cada campaña individual).
// ---------------------------------------------------------------------------

export function computeRevenueOpportunity(row) {
  const { impressions, clicks, conversions, conv_value, lost_is_budget, impr_share } = row;
  const base = { campaign: row.campaign, campaign_type: row.campaign_type, bid_strategy: row.bid_strategy };

  if (Number.isNaN(impr_share) || impr_share <= 0 || Number.isNaN(lost_is_budget) || Number.isNaN(impressions) || impressions <= 0) {
    return { ...base, has_data: false, revenue_lost: 0, conversions_lost: 0 };
  }

  const totalQueries = impressions / impr_share;
  const availableQueries = totalQueries * (1 - lost_is_budget);
  const adAuctionWinRate = availableQueries > 0 ? impressions / availableQueries : 0;

  const potentialImpressions = adAuctionWinRate * totalQueries;
  const potentialImprShare = totalQueries > 0 ? potentialImpressions / totalQueries : 0;
  const newLostIsRank = Math.max(0, 1 - potentialImprShare);

  const ctr = !Number.isNaN(row.ctr) ? row.ctr : (impressions > 0 ? clicks / impressions : 0);
  // A propósito NUNCA se usa row.conv_rate acá — ese campo es "Conv. rate"
  // de Google (conversions_from_interactions_rate = conversiones ÷
  // interacciones, no ÷ clics). Para Search, interacciones ≈ clics, así que
  // no se nota; para Performance Max/Video/Display, una interacción incluye
  // vistas y otros engagements además de clics, así que ese campo sale
  // mucho más chico que conversiones/clics real. Como potentialClicks de
  // acá SÍ está en base clics (ctr = clics/impresiones), multiplicarlo por
  // el conv_rate de Google subestimaba brutalmente las conversiones
  // potenciales en PMax (bug real reportado por cesar 2026-08-11: una
  // campaña con 30 conversiones reales proyectaba solo 1 conversión
  // potencial). Acá siempre se deriva del mismo par clics/conversiones que
  // ya se usa para todo lo demás del embudo.
  const convRate = clicks > 0 ? conversions / clicks : 0;
  const validConvValue = !Number.isNaN(conv_value) ? conv_value : 0;
  const avgBasketSize = conversions > 0 ? validConvValue / conversions : 0;

  const potentialClicks = potentialImpressions * ctr;
  const potentialConversions = potentialClicks * convRate;
  const potentialConvValue = potentialConversions * avgBasketSize;

  const conversionsLost = Math.max(0, potentialConversions - (Number.isNaN(conversions) ? 0 : conversions));
  const revenueLost = Math.max(0, potentialConvValue - validConvValue);

  return {
    ...base,
    has_data: true,
    impressions,
    conv_value: validConvValue,
    total_queries: totalQueries,
    available_queries: availableQueries,
    ad_auction_win_rate: adAuctionWinRate,
    potential_impressions: potentialImpressions,
    potential_impr_share: potentialImprShare,
    new_lost_is_rank: newLostIsRank,
    potential_clicks: potentialClicks,
    potential_conversions: potentialConversions,
    conversions_lost: conversionsLost,
    potential_conv_value: potentialConvValue,
    revenue_lost: revenueLost,
  };
}

export function summarizeRevenueOpportunity(rows) {
  const totalCost = rows.reduce((s, r) => s + (Number.isNaN(r.cost) ? 0 : r.cost), 0);
  const totalConvValue = rows.reduce((s, r) => s + (Number.isNaN(r.conv_value) ? 0 : r.conv_value), 0);
  const roas = totalCost > 0 ? totalConvValue / totalCost : null;

  const opportunities = rows.map((r) => {
    const opp = computeRevenueOpportunity(r);
    return {
      ...opp,
      cost: r.cost, conversions: r.conversions, clicks: r.clicks,
      impr_share: r.impr_share, lost_is_budget: r.lost_is_budget, lost_is_rank: r.lost_is_rank,
      campaign_roas: !Number.isNaN(r.cost) && r.cost > 0 && !Number.isNaN(r.conv_value) ? r.conv_value / r.cost : null,
    };
  });

  const totalRevenueLost = opportunities.reduce((s, o) => s + o.revenue_lost, 0);
  const totalConversionsLost = opportunities.reduce((s, o) => s + o.conversions_lost, 0);
  const extraBudget = roas && roas > 0 ? totalRevenueLost / roas : null;

  opportunities.sort((a, b) => b.revenue_lost - a.revenue_lost);

  return {
    roas,
    total_cost: totalCost,
    total_conv_value: totalConvValue,
    revenue_lost: totalRevenueLost,
    conversions_lost: totalConversionsLost,
    extra_budget: extraBudget,
    opportunities,
  };
}

// Agrega la serie diaria de Impression Share (una fila por campaña y día,
// ver fetch_impression_share_daily en google_ads_client.py) a una fila por
// día, ponderada por impresiones — mismo criterio que usa Google Ads para
// el Impression Share de cuenta. campaignNames, si se pasa (Set o array),
// filtra a solo esas campañas antes de agregar — así el gráfico de
// tendencia de Oportunidad de ingresos se recalcula al cambiar el filtro
// de campaña/hotel/marca sin necesidad de volver a llamar la API.
export function aggregateImpressionShareDaily(dailyRows, campaignNames) {
  const filterSet = campaignNames ? new Set(campaignNames) : null;
  const byDate = new Map();
  for (const r of (dailyRows || [])) {
    if (filterSet && !filterSet.has(r.campaign_name)) continue;
    const impr = Number(r.impr) || 0;
    if (!byDate.has(r.date)) byDate.set(r.date, { impr: 0, isW: 0, budgetW: 0, rankW: 0 });
    const b = byDate.get(r.date);
    b.impr += impr;
    b.isW += (r.impr_share || 0) * impr;
    b.budgetW += (r.lost_is_budget || 0) * impr;
    b.rankW += (r.lost_is_rank || 0) * impr;
  }
  return [...byDate.keys()].sort().map((date) => {
    const b = byDate.get(date);
    return {
      date,
      impr_share: b.impr > 0 ? b.isW / b.impr : null,
      lost_is_budget: b.impr > 0 ? b.budgetW / b.impr : null,
      lost_is_rank: b.impr > 0 ? b.rankW / b.impr : null,
    };
  });
}

// Cruza lo que AI Max sirvió de verdad (término de búsqueda + landing page
// + titular) contra los negativos que YA están escritos en la cuenta real
// (no la clasificación núcleo/excepción de Negativización, que es efímera)
// — para avisar si AI Max está sirviendo búsquedas que el equipo ya decidió
// evitar en esa misma campaña. Heurística deliberadamente simple (substring,
// no simula los tipos de concordancia de Google): un match es una señal
// para revisar a mano, no una certeza — mismo criterio que "revisar" en
// Negativización.
export function crossReferenceAiMaxServed(servedRows, negativeRows) {
  const negativesByCampaign = new Map();
  for (const n of (negativeRows || [])) {
    if (!n.campaign_id || !n.text) continue;
    if (!negativesByCampaign.has(n.campaign_id)) negativesByCampaign.set(n.campaign_id, []);
    negativesByCampaign.get(n.campaign_id).push(n.text.toLowerCase());
  }
  return (servedRows || []).map((row) => {
    const negatives = negativesByCampaign.get(row.campaign_id) || [];
    const termLower = (row.search_term || '').toLowerCase();
    const matched = negatives.find((neg) => termLower.includes(neg));
    return { ...row, conflict: !!matched, conflict_term: matched || null };
  });
}

// Agrega el embudo completo (escenario actual vs. sin límite de
// presupuesto) sobre el conjunto de campañas ya filtrado — para el
// diagrama "de dónde venimos, a dónde podríamos llegar". Se suman las
// cantidades (impresiones, clics, conversiones, etc.) y las tasas
// (Impression Share, CTR, etc.) se derivan de esas sumas, no se promedian
// directamente — mismo criterio que usa la referencia externa para
// agregar varias campañas en un solo embudo.
export function buildOpportunityFunnel(opportunities) {
  const valid = opportunities.filter((o) => o.has_data);
  const sum = (key) => valid.reduce((s, o) => s + (Number.isNaN(o[key]) ? 0 : (o[key] || 0)), 0);

  const investment = sum("cost");
  const totalQueries = sum("total_queries");
  const availableQueries = sum("available_queries");
  const impressions = sum("impressions");
  const clicks = sum("clicks");
  const conversions = sum("conversions");
  const convValue = sum("conv_value");
  const potentialImpressions = sum("potential_impressions");
  const potentialClicks = sum("potential_clicks");
  const potentialConversions = sum("potential_conversions");
  const potentialConvValue = sum("potential_conv_value");
  const conversionsLost = sum("conversions_lost");
  const revenueLost = sum("revenue_lost");

  const lostIsBudgetPct = totalQueries > 0 ? 1 - availableQueries / totalQueries : 0;
  const imprSharePct = totalQueries > 0 ? impressions / totalQueries : 0;
  const lostIsRankPct = Math.max(0, 1 - imprSharePct - lostIsBudgetPct);
  const adAuctionWinRate = availableQueries > 0 ? impressions / availableQueries : 0;
  const potentialImprSharePct = totalQueries > 0 ? potentialImpressions / totalQueries : 0;
  const newLostIsRankPct = Math.max(0, 1 - potentialImprSharePct);

  const roas = investment > 0 ? convValue / investment : null;
  const extraBudget = roas && roas > 0 ? revenueLost / roas : null;

  return {
    has_data: valid.length > 0,
    investment, totalQueries, availableQueries, lostIsBudgetPct, lostIsRankPct, imprSharePct, adAuctionWinRate,
    impressions, clicks, conversions, convValue,
    potentialImpressions, potentialImprSharePct, newLostIsRankPct, potentialClicks, potentialConversions, potentialConvValue,
    conversionsLost, revenueLost, extraBudget,
    investmentUnconstrained: investment + (extraBudget || 0),
  };
}

// ---------------------------------------------------------------------------
// Función 2 — Negativización de términos de búsqueda
// ---------------------------------------------------------------------------

const TERM_COLUMN_ALIASES = {
  term: ["Término de búsqueda", "Search term"],
  clicks: ["Clics", "Clicks"],
  impr: ["Impr.", "Impressions"],
  cost: ["Costo", "Cost"],
  conversions: ["Conversiones", "Conversions"],
};

function locateHeaderAndParse(text, aliasCandidates) {
  const cleanText = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const lines = cleanText.split("\n").filter((l) => l.trim() !== "");
  if (!lines.length) return null;
  const delimiters = ["\t", ",", ";"];
  for (const delim of delimiters) {
    const rows = parseDelimited(lines.join("\n"), delim);
    for (let i = 0; i < Math.min(rows.length, 6); i++) {
      const cells = rows[i].map((c) => c.trim());
      if (aliasCandidates.some((a) => cells.includes(a))) {
        const headers = cells;
        const records = rows.slice(i + 1).map((r) => {
          const obj = {};
          headers.forEach((h, idx) => { obj[h] = r[idx] !== undefined ? r[idx] : ""; });
          return obj;
        });
        return { headers, records };
      }
    }
  }
  return null;
}

export function loadSearchTerms(text) {
  // El export nativo de "Términos de búsqueda" de Google Ads trae 2 líneas
  // de título antes del encabezado real, y puede venir en UTF-16/tabs o
  // como CSV estándar — se busca la fila de encabezado entre las primeras.
  let parsed = locateHeaderAndParse(text, TERM_COLUMN_ALIASES.term);
  if (!parsed) parsed = textToTable(text);
  const { headers, records } = parsed;
  const termCol = findColumn(headers, TERM_COLUMN_ALIASES.term);
  if (!termCol) throw new Error("No se encontró una columna de término de búsqueda reconocible.");
  // Mismo caso que en Función 1 (loadCampaignReport): el export nativo de
  // Google Ads puede poner la etiqueta "Total: ..." en una columna distinta
  // a la del término de búsqueda, dejando esa columna como "--" o vacía —
  // eso no lo detectaba el filtro original y la fila se colaba como si
  // fuera un término real, con sus métricas ya agregadas. Se descarta si
  // CUALQUIER columna de la fila empieza con "Total:", igual que en Función 1.
  const isTotalRow = (r) => Object.values(r).some((v) => /^\s*total\s*:/i.test(String(v ?? "")));
  const filtered = records.filter((r) => r[termCol] && r[termCol] !== "--" && !isTotalRow(r));
  return filtered.map((r) => {
    const row = { term: String(r[termCol]) };
    for (const field of ["clicks", "impr", "cost", "conversions"]) {
      const col = findColumn(headers, TERM_COLUMN_ALIASES[field]);
      const v = col ? toNumber(r[col]) : 0;
      row[field] = Number.isNaN(v) ? 0 : v;
    }
    return row;
  });
}

// Misma forma de fila que loadSearchTerms, pero a partir de filas ya
// estructuradas de la API (server.py → /api/google-ads/search-terms), que
// además traen la campaña de cada término — necesaria para poder subir el
// negativo a la campaña correcta después. Un mismo término puede repetirse
// en varias filas si apareció en más de un grupo de anuncios de la misma
// campaña; se suma en una sola fila por (término, campaña).
export function loadSearchTermsFromApi(apiRows) {
  const byKey = new Map();
  for (const r of (apiRows || [])) {
    const term = String(r.term || '').trim();
    if (!term) continue;
    const campaignId = r.campaign_id != null ? String(r.campaign_id) : null;
    const key = `${term}::${campaignId}`;
    const existing = byKey.get(key);
    // r.cost === null → categoría de Performance Max (campaign_search_term_insight
    // no trae costo por categoría, a diferencia de un término Search real).
    // cost_na queda en true si CUALQUIER fila que aportó a este término no
    // traía costo, para que la interfaz muestre "N/D" en vez de un $0.00
    // que insinuaría que ese término no costó nada.
    if (existing) {
      existing.clicks += Number(r.clicks) || 0;
      existing.impr += Number(r.impr) || 0;
      if (r.cost == null) { existing.cost_na = true; } else { existing.cost += Number(r.cost) || 0; }
      existing.conversions += Number(r.conversions) || 0;
      if (r.is_category) existing.is_category = true;
      if (r.pmax) existing.pmax = true;
    } else {
      byKey.set(key, {
        term,
        clicks: Number(r.clicks) || 0,
        impr: Number(r.impr) || 0,
        cost: r.cost == null ? 0 : Number(r.cost) || 0,
        cost_na: r.cost == null,
        conversions: Number(r.conversions) || 0,
        campaign_id: campaignId,
        campaign_name: r.campaign_name || 'N/D',
        is_category: !!r.is_category,
        pmax: !!r.pmax,
      });
    }
  }
  return [...byKey.values()];
}

function normalizeAccents(text) {
  const accents = { "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u" };
  let out = String(text).toLowerCase();
  for (const [a, b] of Object.entries(accents)) out = out.split(a).join(b);
  return out;
}

export function classifyTerms(rows, coreTerms, exceptions) {
  const coreN = (coreTerms || []).map(normalizeAccents).filter(Boolean);
  const excN = (exceptions || []).map(normalizeAccents).filter(Boolean);
  return rows.map((r) => {
    const norm = normalizeAccents(r.term);
    const matchesCore = coreN.some((c) => norm.includes(c));
    const matchesExc = excN.some((e) => norm.includes(e));
    let clasificacion = "negativizar";
    if (matchesExc && matchesCore) clasificacion = "revisar";
    else if (matchesCore) clasificacion = "mantener";
    return { ...r, clasificacion };
  });
}

export function summarizeClassification(rows) {
  const cats = ["mantener", "revisar", "negativizar"];
  const out = {};
  for (const c of cats) {
    const sub = rows.filter((r) => r.clasificacion === c);
    out[c] = {
      terminos: sub.length,
      costo: sub.reduce((s, r) => s + r.cost, 0),
      clics: sub.reduce((s, r) => s + r.clicks, 0),
      conversiones: sub.reduce((s, r) => s + (r.conversions || 0), 0),
    };
  }
  return out;
}

// ---------------------------------------------------------------------------
// Función 3 — Generador de copys desde URL / HTML
// ---------------------------------------------------------------------------

export const HEADLINE_LIMIT = 30;
export const DESCRIPTION_LIMIT = 90;

const OFFER_PATTERNS = [
  /\d{1,3}\s?%\s?(de\s)?(descuento|off)/i,
  /(hasta|desde)\s+\d{1,3}\s?%/i,
  /env[íi]o\s+gratis/i,
  /entrega\s+gratis/i,
  /todo\s+inclu[íi]do/i,
  /sin\s+costo/i,
  /cuotas?\s+sin\s+inter[ée]s/i,
  /garant[íi]a\s+(de\s+)?\d+\s+(d[íi]as|meses|a[ñn]os)/i,
  /\d+x\d+/i,
  /[$€]\s?\d[\d.,]*/,
  /(oferta|promoci[óo]n)\s+(especial|exclusiva|limitada)?/i,
  /reserva\s+(ya|ahora|hoy)/i,
  /[úu]ltimas?\s+unidades/i,
  /solo\s+por\s+hoy/i,
];
const GENERIC_OFFERS = ["Precios Especiales", "Oferta Disponible", "Promoción Vigente"];

// El sitio es de hospedaje/viajes vs. retail genérico cambia el verbo y el
// tono correctos ("Reserva tu suite" suena natural, "Compra tu suite" no) —
// se detecta por palabras del rubro en dominio/título/H1/keyword.
const TRAVEL_HINTS = [
  "hotel", "resort", "suite", "hostal", "hostel", "apart", "playa", "spa",
  "reserva", "vuelo", "tour", "viaje", "turismo", "booking", "alojamiento",
  "cabana", "posada", "lodge", "villa", "glamping", "todo incluido",
];

function detectVocab(signals) {
  const haystack = normalizeAccents(`${signals.domain} ${signals.title} ${signals.h1} ${signals.keyword}`);
  const isTravel = TRAVEL_HINTS.some((h) => haystack.includes(h));
  return isTravel
    ? { verb: "Reserva", verbLower: "reserva", accion: "Reserva ya", accion2: "Vive la experiencia", cliente: "huéspedes" }
    : { verb: "Compra", verbLower: "compra", accion: "Compra ya", accion2: "Pide el tuyo hoy", cliente: "clientes" };
}

const HEADLINE_TEMPLATES = [
  "{keyword}", "{keyword} Oficial", "{verb} {keyword}", "{keyword} Hoy",
  "{keyword}: Oferta", "Descuento en {keyword}", "Vive {keyword}",
  "Mejor Precio: {keyword}", "{keyword} Garantizado", "{verb} {keyword} Ya",
  "{keyword} Disponible Ya", "{brand}: {keyword}", "{keyword} - {brand}",
  "{verb} Online: {keyword}", "{keyword} Sin Costo Extra", "{brand} Oficial",
  "{keyword} | Precio Especial", "No Te Pierdas {keyword}", "{keyword}: Cupos Limitados",
  "Última Oportunidad: {keyword}", "{keyword}, Elegido por Miles", "Así Es {keyword}",
  "{keyword} Te Espera", "Todos Hablan de {keyword}", "{keyword}: Precio de Hoy",
];
const DESCRIPTION_TEMPLATES = [
  "Descubre {keyword}. {offer}. {accion2} que estabas buscando.",
  "{keyword} al mejor precio. {offer}. {accion} y compruébalo tú mismo.",
  "{offer} en {keyword}. Miles de {cliente} ya lo disfrutan. {accion}.",
  "Encuentra {keyword} con garantía. {offer}. Todo listo en minutos.",
  "{brand} te espera con {keyword}. {offer}. Calidad que se nota.",
  "{keyword} disponible ahora. {offer}. Sin complicaciones, sin letras chicas.",
  "Conoce {keyword} de {brand}. {offer}. Atención real, todos los días.",
  "{offer} exclusiva en {keyword}. La oportunidad que esperabas, hoy.",
  "{keyword}: la opción preferida por miles de {cliente}. {offer}.",
  "Todo lo que buscas en {keyword} está aquí. {offer}. {accion}.",
  "{keyword} sin vueltas: {offer}. Así de fácil, así de rápido.",
  "{offer}. {keyword} pensado para que no tengas que preocuparte por nada.",
];

function clean(text) { return String(text || "").replace(/\s+/g, " ").trim(); }

function fit(text, limit) {
  text = clean(text);
  if (text.length <= limit) return text;
  let truncated = text.slice(0, limit);
  const lastSpace = truncated.lastIndexOf(" ");
  if (lastSpace > -1) truncated = truncated.slice(0, lastSpace);
  return truncated.trim();
}

// Muletillas de <title> que no aportan nada a marca/keyword y solo las
// alargan ("... Sitio Oficial", "... | Home").
const TITLE_FILLER = /\b(sitio oficial|p[aá]gina oficial|official site|home ?page)\b\.?\s*$/i;

function guessBrandAndKeyword(title, h1, domain) {
  const domainRoot = domain.replace(/^www\./, "").split(".")[0].toLowerCase();
  const cleanTitle = title ? clean(title.replace(TITLE_FILLER, "")) : "";
  const parts = cleanTitle ? cleanTitle.split(/\s*[|\-–:•]\s*/).map((p) => p.trim()).filter(Boolean) : [];
  let brand = null;
  if (parts.length > 1) {
    for (const part of parts) {
      const words = (part.toLowerCase().match(/[a-záéíóúñ]+/g) || []);
      if (words.some((w) => w.length >= 4 && domainRoot.includes(w))) { brand = part; break; }
    }
    if (!brand) brand = parts.reduce((a, b) => (b.length < a.length ? b : a));
  } else if (parts.length === 1) {
    // El <title> no trae separadores reales (frecuente en SEO de hoteles:
    // una sola frase larga) — en vez de usar el título completo como marca,
    // se busca el nombre del dominio dentro del texto y se toma una ventana
    // corta de palabras alrededor, para no arrastrar relleno tipo "en
    // Cartagena" o "Sitio Oficial" dentro del nombre de marca.
    const words = parts[0].split(/\s+/);
    const idx = words.findIndex((w) => {
      const bare = w.toLowerCase().replace(/[^a-záéíóúñ]/g, "");
      return bare.length >= 4 && domainRoot.includes(bare);
    });
    if (idx > -1) brand = words.slice(idx, idx + 3).join(" ");
  }
  if (!brand) brand = domainRoot.charAt(0).toUpperCase() + domainRoot.slice(1);

  let keyword = h1 ? h1.trim() : null;
  if (!keyword && parts.length > 1) {
    const remaining = parts.filter((p) => p !== brand);
    keyword = remaining.length ? remaining.reduce((a, b) => (b.length > a.length ? b : a)) : parts[0];
  }
  if (!keyword && parts.length === 1) keyword = parts[0];
  if (!keyword) keyword = brand;
  return { brand, keyword };
}

// Chrome de sitio que casi nunca es copy de producto — filtra lo que se
// cuele suelto fuera de <nav>/<footer> (p. ej. un selector de idioma que no
// usa markup semántico). Se compara ya sin acentos y en minúsculas.
const MENU_STOPWORDS = new Set([
  "login", "log in", "iniciar sesion", "cerrar sesion", "mi cuenta", "my account",
  "idioma", "idiomas", "language", "languages", "espanol", "ingles", "english", "spanish",
  "es", "en", "fr", "pt", "de", "it",
  "menu", "buscar", "search", "carrito", "cart",
  "inicio", "home", "mapa", "mapa del sitio", "sitemap", "site map",
  // Microcopy genérico de UI/formularios/filtros — no es copy de producto,
  // aunque no viva dentro de <nav>/<header>/<footer> (p. ej. un botón "Ver
  // más" suelto en medio de una tarjeta de contenido).
  "ver mas", "leer mas", "conocer mas", "saber mas", "mas informacion",
  "acceder", "ver todo", "ver todos", "ver todas", "ver todas las ofertas",
  "solicitar presupuesto", "solicitar informacion", "contactar", "contactanos",
  "escribenos", "enviar", "suscribirse", "registrarse", "comparar", "compartir",
  "imprimir", "volver", "regresar", "siguiente", "anterior", "empezar", "comenzar",
  "filtrar", "ordenar", "aplicar filtros", "limpiar filtros", "aceptar", "rechazar",
  "cerrar", "cancelar", "guardar", "ayuda", "preguntas frecuentes", "faq",
  "terminos y condiciones", "politica de privacidad", "aviso legal", "cookies",
].map(normalizeAccents));

export function extractSignals(html, url) {
  const doc = new DOMParser().parseFromString(html, "text/html");
  let domain = "sitio.com";
  try { domain = new URL(url).hostname; } catch (e) { /* keep default */ }

  const title = clean(doc.title || "");
  const metaTag = doc.querySelector('meta[name="description"]');
  const metaDescription = metaTag ? clean(metaTag.getAttribute("content")) : "";
  const h1el = doc.querySelector("h1");
  const h1 = h1el ? clean(h1el.textContent) : "";
  const h2s = Array.from(doc.querySelectorAll("h2")).map((h) => clean(h.textContent)).filter(Boolean);

  // Quita ruido que nunca es copy real antes de extraer listas/links/texto:
  // scripts y hojas de estilo (incluidas las que vienen embebidas en SVGs de
  // íconos dentro de <li>), y los bloques de navegación/encabezado/pie de
  // página, que casi siempre son menú (Login, Idiomas, Mapa, Habitaciones...)
  // y no producto. Muchos sitios no usan <nav> semántico — el navbar vive en
  // un <div class="navbar__..."> o similar — por eso también se cubren
  // patrones de clase típicos de menús (navbar, navigator, nav__, main-nav).
  doc.querySelectorAll(
    'script, style, noscript, nav, header, footer, [role="navigation"], ' +
    '[class*="navbar"], [class*="navigator"], [class*="nav__"], [class*="main-nav"], [class*="site-nav"]'
  ).forEach((el) => el.remove());

  const isMenuish = (t) => MENU_STOPWORDS.has(normalizeAccents(t));
  const liTexts = Array.from(doc.querySelectorAll("li")).map((li) => clean(li.textContent)).filter((t) => t.length >= 3 && t.length <= 100 && !isMenuish(t));
  const ctaTexts = Array.from(doc.querySelectorAll("a, button")).map((t) => clean(t.textContent)).filter((t) => t.length >= 3 && t.length <= 40 && !isMenuish(t));

  const fullText = clean(doc.body ? doc.body.textContent : "");
  const offers = [];
  for (const pattern of OFFER_PATTERNS) {
    const re = new RegExp(pattern.source, pattern.flags.includes("g") ? pattern.flags : pattern.flags + "g");
    let m;
    while ((m = re.exec(fullText)) !== null) {
      const phrase = clean(m[0]);
      if (phrase && !offers.includes(phrase)) offers.push(phrase);
      if (!re.global) break;
    }
  }
  const finalOffers = offers.slice(0, 10).length ? offers.slice(0, 10) : GENERIC_OFFERS;

  const { brand, keyword } = guessBrandAndKeyword(title, h1, domain);

  // offers_detected: solo las ofertas que de verdad aparecen en la página (offers cae a frases genéricas si no hay ninguna).
  return { title, meta_description: metaDescription, h1, h2s, li_texts: liTexts, cta_texts: ctaTexts, offers: finalOffers, offers_detected: offers.slice(0, 10), brand, keyword, domain };
}

// Evita duplicar texto cuando la oferta detectada ya forma parte de la
// keyword (p. ej. keyword "Todo Incluido en Playa Manzanillo" + oferta
// "Todo Incluido" produciría "Todo Incluido en Todo Incluido en...").
function pickOffer(offers, keyword, i) {
  const kwNorm = normalizeAccents(keyword || "");
  const nonOverlapping = offers.filter((o) => !kwNorm.includes(normalizeAccents(o)));
  const pool = nonOverlapping.length ? nonOverlapping : offers;
  return pool[i % pool.length];
}

function stripBrandAndDangling(text, brand) {
  if (!brand || !text) return "";
  const escaped = brand.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  let stripped = text.replace(new RegExp(escaped, "gi"), "");
  stripped = clean(stripped.replace(/^[\s\-–:|]+|[\s\-–:|]+$/g, ""));
  const words = stripped.split(" ").filter(Boolean);
  while (words.length > 1 && DANGLING_WORDS.has(normalizeAccents(words[0]))) words.shift();
  while (words.length > 1 && DANGLING_WORDS.has(normalizeAccents(words[words.length - 1]).replace(/[:,.]$/, ""))) words.pop();
  return words.join(" ");
}

// Corta la marca del H1/keyword para no repetirla en plantillas tipo
// "{brand}: {keyword}". Si al quitar la marca (y las preposiciones colgantes
// que quedan, ver stripBrandAndDangling) sobra muy poco — como el H1 real de
// estelarplayamanzanillo.com, "ESTELAR Playa Manzanillo en Colombia", que
// tras quitar la marca solo deja "Colombia" — se intenta lo mismo con el
// <title> de la página, que suele traer más contenido de valor (ofertas,
// ciudad) antes del sufijo de marca.
function keywordWithoutBrand(signals) {
  const { keyword, brand, title } = signals;
  if (!brand || !keyword) return keyword;
  const fromH1 = stripBrandAndDangling(keyword, brand);
  if (fromH1.length >= 12) return fromH1;
  const fromTitle = stripBrandAndDangling(clean((title || "").replace(TITLE_FILLER, "")), brand);
  if (fromTitle.length >= 12) return fromTitle;
  return fromH1.length >= 6 ? fromH1 : keyword;
}

// Preposiciones/artículos que no deben quedar como última palabra de un
// titular — dejan la frase colgando ("Suites frente al" en vez de
// "Suites frente al mar").
const DANGLING_WORDS = new Set(
  ["a", "al", "de", "del", "en", "con", "para", "el", "la", "los", "las", "un", "una", "y", "o", "que", "su", "sus"].map(normalizeAccents)
);
function trimDangling(text) {
  text = text.replace(/[\s\-–:|]+$/, "");
  const words = text.split(" ");
  while (words.length > 1 && DANGLING_WORDS.has(normalizeAccents(words[words.length - 1]).replace(/[:,.]$/, ""))) {
    words.pop();
  }
  return words.join(" ").replace(/[\s\-–:|]+$/, "");
}
function fitHeadline(text) { return trimDangling(fit(text, HEADLINE_LIMIT)); }
// Mismo recorte para descripciones: un párrafo real de la página que exceda
// el límite no debe quedar cortado en una preposición/artículo suelto.
function fitDescription(text) { return trimDangling(fit(text, DESCRIPTION_LIMIT)); }

// Recorta a las primeras palabras que quepan en maxChars, en límite de
// palabra completa — evita que un keyword largo (p. ej. un H1 completo)
// combinado con texto de plantilla quede cortado a medio pensamiento
// ("...frente al mar en" en vez de "...en Cartagena").
function shortKeyword(keyword, maxChars = 22) {
  if (!keyword || keyword.length <= maxChars) return keyword;
  const words = keyword.split(/\s+/);
  let out = "";
  for (const w of words) {
    const candidate = out ? `${out} ${w}` : w;
    if (candidate.length > maxChars) break;
    out = candidate;
  }
  return trimDangling(out || words[0]);
}

export function generateHeadlines(signals, n = 15) {
  const candidates = [];
  const vocab = detectVocab(signals);
  const keywordShort = keywordWithoutBrand(signals);
  const keywordTight = shortKeyword(keywordShort);
  for (const raw of [signals.title, signals.h1, ...signals.h2s, ...signals.cta_texts]) {
    if (raw) candidates.push(fitHeadline(raw));
  }
  // Páginas sin H1/título distinto del nombre de marca dejan keyword===brand
  // — plantillas que combinan ambos ("{brand}: {keyword}") quedarían
  // repetidas ("Hotel X: Hotel X"), así que se omiten en ese caso.
  const keywordEqualsBrand = normalizeAccents(keywordTight) === normalizeAccents(signals.brand);
  for (const template of HEADLINE_TEMPLATES) {
    const isBare = template === "{keyword}";
    if (!isBare && keywordEqualsBrand && template.includes("{brand}") && template.includes("{keyword}")) continue;
    const kw = isBare ? signals.keyword : keywordTight;
    const text = template.replace(/\{keyword\}/g, kw).replace(/\{brand\}/g, signals.brand).replace(/\{verb\}/g, vocab.verb);
    candidates.push(fitHeadline(text));
  }
  const seen = new Set(); const result = [];
  for (const c of candidates) {
    const key = c.toLowerCase();
    if (c && !seen.has(key)) { seen.add(key); result.push(c); }
    if (result.length === n) break;
  }
  const fallbacks = [
    "Oferta Especial Hoy", `${vocab.verb} Seguro Online`, "Cupos Limitados",
    "Atención Personalizada", "Precios Increíbles", "Calidad Garantizada",
    "Disponibilidad Limitada", "Miles Ya Confían en Nosotros",
  ];
  let i = 0;
  while (result.length < n && i < 50) {
    const extra = fitHeadline(fallbacks[i % fallbacks.length]);
    if (!seen.has(extra.toLowerCase())) { seen.add(extra.toLowerCase()); result.push(extra); }
    i++;
  }
  return result.slice(0, n);
}

export function generateDescriptions(signals, n = 10) {
  const candidates = [];
  const vocab = detectVocab(signals);
  if (signals.meta_description) candidates.push(fitDescription(signals.meta_description));
  for (const li of signals.li_texts) candidates.push(fitDescription(li));
  const keywordShort = keywordWithoutBrand(signals);
  const keywordEqualsBrand = normalizeAccents(keywordShort) === normalizeAccents(signals.brand);
  DESCRIPTION_TEMPLATES.forEach((template, i) => {
    const usesBrand = template.includes("{brand}");
    if (keywordEqualsBrand && usesBrand && template.includes("{keyword}")) return;
    const offer = pickOffer(signals.offers, signals.keyword, i);
    const kw = usesBrand ? keywordShort : signals.keyword;
    const text = template
      .replace(/\{keyword\}/g, kw)
      .replace(/\{brand\}/g, signals.brand)
      .replace(/\{offer\}/g, offer)
      .replace(/\{accion2\}/g, vocab.accion2)
      .replace(/\{accion\}/g, vocab.accion)
      .replace(/\{cliente\}/g, vocab.cliente);
    candidates.push(fitDescription(text));
  });
  const seen = new Set(); const result = [];
  for (const c of candidates) {
    const key = c.toLowerCase();
    if (c && c.length >= 10 && !seen.has(key)) { seen.add(key); result.push(c); }
    if (result.length === n) break;
  }
  const fallbackShapes = [
    (kw, offer) => `${kw} con la confianza de ${signals.brand}. ${offer}. ${vocab.accion} y compruébalo.`,
    (kw, offer) => `${vocab.accion2}: ${kw}. ${offer}. Miles de ${vocab.cliente} ya lo hicieron.`,
    (kw, offer) => `${offer} en ${kw}. Rápido, claro y sin sorpresas de última hora.`,
  ];
  let i = 0;
  while (result.length < n && i < 50) {
    const offer = pickOffer(signals.offers, signals.keyword, i);
    const shape = fallbackShapes[i % fallbackShapes.length];
    const text = fitDescription(shape(keywordShort, offer));
    if (!seen.has(text.toLowerCase())) { seen.add(text.toLowerCase()); result.push(text); }
    i++;
  }
  return result.slice(0, n);
}

// Datos de ejemplo listos para un clic — permiten demostrar cada función
// sin depender de que el usuario tenga un archivo real a la mano.
export const SAMPLE_CAMPAIGN_CSV = `Campaign,Campaign status,Budget,Impr.,Clicks,CTR,Avg. CPC,Cost,Conversions,Cost / conv.,Conv. rate,Search Lost IS (budget),Search Lost IS (rank)
Search - Marca Estelar Manzanillo,Enabled,$50.00,12000,480,4.00%,$0.35,$168.00,22,$7.64,4.58%,2.00%,3.00%
Search - Habitaciones Cartagena,Enabled,$80.00,9000,300,3.33%,$1.20,$360.00,6,$60.00,2.00%,5.00%,8.00%
Search - Genérico Hoteles Caribe,Enabled,$60.00,15000,180,1.20%,$0.90,$162.00,9,$18.00,5.00%,4.00%,6.00%
Display - Remarketing,Enabled,$30.00,200000,800,0.40%,$0.15,$120.00,15,$8.00,1.88%,0.00%,0.00%
Search - Ofertas Fin de Semana,Enabled,$40.00,8000,320,4.00%,$0.45,$144.00,18,$8.00,5.63%,22.00%,3.00%
Search - Todo Incluido,Enabled,$70.00,11000,400,3.64%,$0.60,$240.00,14,$17.14,3.50%,2.00%,25.00%
Performance Max - Reservas,Enabled,$100.00,50000,900,1.80%,$0.70,$630.00,35,$18.00,3.89%,5.00%,4.00%
Search - Competidores Brand,Enabled,$35.00,5000,150,3.00%,$1.80,$270.00,3,$90.00,2.00%,1.00%,2.00%
Search - Bodas y Eventos,Enabled,$20.00,2000,60,3.00%,$0.50,$30.00,2,$15.00,3.33%,0.00%,1.00%
Search - Corporativo,Paused,$25.00,1000,25,2.50%,$0.60,$15.00,1,$15.00,4.00%,0.00%,0.00%
Total: all campaigns,--,,313000,3615,,,"$2,139.00",125,,,,`;

// Mismas campañas que SAMPLE_CAMPAIGN_CSV pero de un periodo anterior, con
// diferencias intencionales (CPA de marca subió, CTR de Todo Incluido bajó,
// Performance Max perdió conversiones) — solo para demostrar la Comparativa
// de periodos con un clic, sin depender de que el usuario tenga a mano dos
// archivos reales.
export const SAMPLE_CAMPAIGN_CSV_PREVIOUS = `Campaign,Campaign status,Budget,Impr.,Clicks,CTR,Avg. CPC,Cost,Conversions,Cost / conv.,Conv. rate,Search Lost IS (budget),Search Lost IS (rank)
Search - Marca Estelar Manzanillo,Enabled,$50.00,11500,460,4.00%,$0.30,$138.00,25,$5.52,5.43%,1.00%,2.00%
Search - Habitaciones Cartagena,Enabled,$80.00,8800,290,3.30%,$1.15,$333.50,7,$47.64,2.41%,4.00%,7.00%
Search - Genérico Hoteles Caribe,Enabled,$60.00,14500,175,1.21%,$0.88,$154.00,9,$17.11,5.14%,3.00%,5.00%
Display - Remarketing,Enabled,$30.00,195000,780,0.40%,$0.15,$117.00,15,$7.80,1.92%,0.00%,0.00%
Search - Ofertas Fin de Semana,Enabled,$40.00,7800,315,4.04%,$0.44,$138.60,17,$8.15,5.40%,20.00%,3.00%
Search - Todo Incluido,Enabled,$70.00,10800,470,4.35%,$0.49,$230.30,17,$13.55,3.62%,2.00%,20.00%
Performance Max - Reservas,Enabled,$100.00,49000,890,1.82%,$0.68,$605.20,42,$14.41,4.72%,4.00%,3.00%
Search - Competidores Brand,Enabled,$35.00,4900,148,3.02%,$1.75,$259.00,3,$86.33,2.03%,1.00%,2.00%
Search - Bodas y Eventos,Enabled,$20.00,1950,58,2.97%,$0.49,$28.42,2,$14.21,3.45%,0.00%,1.00%
Search - Corporativo,Paused,$25.00,980,24,2.45%,$0.58,$13.92,1,$13.92,4.17%,0.00%,0.00%
Total: all campaigns,--,,305230,3610,,,"$2,017.94",138,,,,`;

// Mismas 10 campañas, con las columnas que necesita Oportunidad de
// ingresos (Search Impr. Share, Conv. value, Bid Strategy) — solo para
// demostrar esa sección con un clic.
export const SAMPLE_CAMPAIGN_CSV_OPPORTUNITY = `Campaign,Campaign status,Budget,Impr.,Clicks,CTR,Avg. CPC,Cost,Conversions,Cost / conv.,Conv. rate,Search Lost IS (budget),Search Lost IS (rank),Search Impr. Share,Conv. value,Bid Strategy Type
Search - Marca Estelar Manzanillo,Enabled,$50.00,12000,480,4.00%,$0.35,$168.00,22,$7.64,4.58%,2.00%,3.00%,90.00%,6600.00,Target ROAS
Search - Habitaciones Cartagena,Enabled,$80.00,9000,300,3.33%,$1.20,$360.00,6,$60.00,2.00%,5.00%,8.00%,80.00%,1500.00,Maximize Conversions
Search - Genérico Hoteles Caribe,Enabled,$60.00,15000,180,1.20%,$0.90,$162.00,9,$18.00,5.00%,4.00%,6.00%,75.00%,1980.00,Maximize Conversions
Display - Remarketing,Enabled,$30.00,200000,800,0.40%,$0.15,$120.00,15,$8.00,1.88%,0.00%,0.00%,95.00%,2700.00,Maximize Conversion Value
Search - Ofertas Fin de Semana,Enabled,$40.00,8000,320,4.00%,$0.45,$144.00,18,$8.00,5.63%,22.00%,3.00%,55.00%,3600.00,Maximize Conversions
Search - Todo Incluido,Enabled,$70.00,11000,400,3.64%,$0.60,$240.00,14,$17.14,3.50%,2.00%,25.00%,70.00%,3920.00,Maximize Conversion Value
Performance Max - Reservas,Enabled,$100.00,50000,900,1.80%,$0.70,$630.00,35,$18.00,3.89%,5.00%,4.00%,85.00%,9100.00,Maximize Conversion Value
Search - Competidores Brand,Enabled,$35.00,5000,150,3.00%,$1.80,$270.00,3,$90.00,2.00%,1.00%,2.00%,92.00%,450.00,Target ROAS
Search - Bodas y Eventos,Enabled,$20.00,2000,60,3.00%,$0.50,$30.00,2,$15.00,3.33%,0.00%,1.00%,88.00%,800.00,Maximize Conversions
Search - Corporativo,Paused,$25.00,1000,25,2.50%,$0.60,$15.00,1,$15.00,4.00%,0.00%,0.00%,90.00%,300.00,Maximize Conversions
Total: all campaigns,--,,313000,3615,,,"$2,139.00",125,,,,,,`;

export const SAMPLE_SEARCH_TERMS_CSV = `Search term,Clicks,Impr.,Cost,Conversions
estelar playa manzanillo,210,3400,240.10,18
hotel estelar manzanillo cartagena,95,1500,88.40,7
reservar estelar manzanillo,60,900,52.00,5
manzanillo del mar apartamentos,42,880,38.75,0
manzanillo del mar cartagena barrio,25,610,19.90,0
hoteles baratos cartagena,110,4200,96.30,1
todo incluido cancun,88,3100,71.20,0
vuelos economicos bogota,54,2000,44.10,0
que hacer en cartagena gratis,37,1500,28.60,0
hotel estelar,140,2600,132.90,9
booking cartagena ofertas,63,1900,55.40,0
trabajo hotel cartagena,18,700,12.30,0
estelar apartamentos amoblados bogota,22,610,17.80,0`;

// Páginas de ejemplo (idénticas en espíritu a las usadas para probar
// copy_generator.py sin salida a internet) — permiten demostrar la función
// sin depender de que el fetch a una URL real no choque con CORS.
export const DEMO_PAGES = {
  completa: {
    label: "Ejemplo: página completa (hotel todo incluido)",
    url: "https://www.hotelesestelar.com/playa-manzanillo",
    html: `<html><head><title>Hotel Estelar Playa Manzanillo | Todo Incluido Cartagena</title>
    <meta name="description" content="Reserva tu Todo Incluido en Estelar Playa Manzanillo, Cartagena. Hasta 20% de descuento reservando online."></head>
    <body>
    <h1>Todo Incluido en Playa Manzanillo</h1>
    <h2>Habitaciones frente al mar</h2>
    <h2>3 piscinas y acceso directo a la playa</h2>
    <ul>
      <li>Desayuno, almuerzo y cena incluidos</li>
      <li>Bebidas nacionales ilimitadas</li>
      <li>Wifi gratis en todo el hotel</li>
      <li>Niños hasta 12 años se hospedan gratis</li>
    </ul>
    <p>Reserva ya y aprovecha hasta 20% de descuento. Cuotas sin interés disponibles.</p>
    <a href="#">Reservar Ahora</a>
    <button>Ver Disponibilidad</button>
    </body></html>`,
  },
  minima: {
    label: "Ejemplo: página mínima (solo título)",
    url: "https://www.hotelboutiquecentro.com/",
    html: `<html><head><title>Hotel Boutique Centro</title></head><body></body></html>`,
  },
};

// ---------------------------------------------------------------------------
// Función 4 — Bookings (reservas reales)
// ---------------------------------------------------------------------------

const BOOKING_COLUMN_ALIASES = {
  alta: ["Alta", "Fecha de alta", "Fecha de reserva", "Booking Date", "Reservation Date"],
  hotel: ["Hotel", "Propiedad", "Property"],
  canal: ["Canal", "Channel"],
  pais: ["Pais", "País", "Country", "Mercado", "Market"],
  afiliado: ["Afiliado", "Affiliate"],
  fecha_entrada: ["Fecha entrada", "Fecha de entrada", "Check-in", "Check In", "Arrival", "Fecha llegada", "Fecha de llegada"],
  fecha_salida: ["Fecha salida", "Fecha de salida", "Check-out", "Check Out", "Departure"],
};

// Decide si un grupo de fechas D/M/AAAA viene como día-primero o
// mes-primero: basta con que UNA fecha tenga un número >12 en alguna
// posición para saberlo sin ambigüedad. Devuelve null si el grupo es
// completamente ambiguo (todas las fechas con ambas posiciones ≤12).
function detectOrderFromValues(rawValues) {
  let sawDayFirst = false;
  let sawMonthFirst = false;
  for (const raw of rawValues) {
    const s = String(raw ?? "").trim();
    const m = s.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-]\d{4}$/);
    if (!m) continue;
    const a = parseInt(m[1], 10), b = parseInt(m[2], 10);
    if (a > 12) sawDayFirst = true;
    if (b > 12) sawMonthFirst = true;
  }
  if (sawDayFirst && !sawMonthFirst) return "DMY";
  if (sawMonthFirst && !sawDayFirst) return "MDY";
  return null;
}

// Convierte texto de fecha en un objeto Date. order ("DMY" o "MDY") ya viene
// decidido por detectDateOrder a partir de todo el archivo, no por celda.
export function parseFlexibleDate(raw, order) {
  order = order === "MDY" ? "MDY" : "DMY";
  if (raw === null || raw === undefined) return null;
  const s = String(raw).trim();
  if (!s) return null;

  if (/^\d{4,6}(\.\d+)?$/.test(s)) {
    const serial = parseFloat(s);
    if (serial > 20000 && serial < 80000) {
      const excelEpochMs = Date.UTC(1899, 11, 30);
      const u = new Date(excelEpochMs + serial * 86400000);
      // El serial se calcula en UTC, pero el resto del código lee la fecha con los métodos locales
      // (getDay, getMonth…): en un huso horario al oeste de UTC (Colombia, México…) el día caería
      // uno antes. Se devuelve la medianoche LOCAL del mismo día de calendario, como las demás ramas.
      if (!Number.isNaN(u.getTime())) return new Date(u.getUTCFullYear(), u.getUTCMonth(), u.getUTCDate());
    }
  }

  let m = s.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})$/);
  if (m) {
    const a = parseInt(m[1], 10), b = parseInt(m[2], 10), year = parseInt(m[3], 10);
    const [day, month] = order === "MDY" ? [b, a] : [a, b];
    if (month >= 1 && month <= 12 && day >= 1 && day <= 31) {
      const d = new Date(year, month - 1, day);
      if (!Number.isNaN(d.getTime())) return d;
    }
    // La combinación no calza con el orden detectado para el archivo — se
    // prueba el orden contrario para esta celda puntual antes de rendirse
    // (mejor una fecha razonable que ninguna).
    const [day2, month2] = order === "MDY" ? [a, b] : [b, a];
    if (month2 >= 1 && month2 <= 12 && day2 >= 1 && day2 <= 31) {
      const d = new Date(year, month2 - 1, day2);
      if (!Number.isNaN(d.getTime())) return d;
    }
  }

  m = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})/);
  if (m) {
    const d = new Date(parseInt(m[1], 10), parseInt(m[2], 10) - 1, parseInt(m[3], 10));
    if (!Number.isNaN(d.getTime())) return d;
  }

  const native = new Date(s);
  if (!Number.isNaN(native.getTime())) return native;

  return null;
}

function daysBetween(a, b) {
  return Math.round((b - a) / 86400000);
}

// Igual que locateHeaderAndParse/textToTable, pero para datos que ya vienen
// como array de arrays (una hoja de Excel leída con valores crudos) en vez
// de texto — ver loadBookingsFromRows más abajo.
export function tableFromRows(rows2D, aliasCandidates) {
  for (let i = 0; i < Math.min(rows2D.length, 6); i++) {
    const cells = (rows2D[i] || []).map((c) => String(c ?? "").trim());
    if (aliasCandidates.some((a) => cells.includes(a))) {
      const headers = cells;
      const records = rows2D.slice(i + 1).map((r) => {
        const obj = {};
        headers.forEach((h, idx) => { obj[h] = r[idx] !== undefined ? r[idx] : ""; });
        return obj;
      });
      return { headers, records };
    }
  }
  const headers = (rows2D[0] || []).map((c) => String(c ?? "").trim());
  const records = rows2D.slice(1).map((r) => {
    const obj = {};
    headers.forEach((h, idx) => { obj[h] = r[idx] !== undefined ? r[idx] : ""; });
    return obj;
  });
  return { headers, records };
}

export function loadBookings(text) {
  let parsed = locateHeaderAndParse(text, BOOKING_COLUMN_ALIASES.alta);
  if (!parsed) parsed = textToTable(text);
  return loadBookingsFromTable(parsed.headers, parsed.records);
}

// rows2D: array de arrays tal como lo entrega XLSX.utils.sheet_to_json(sheet,
// {header:1, raw:true}) — con raw:true los números (incluidas las fechas,
// que Excel guarda como número de días desde 1900) llegan como número real
// de la celda, no como el texto que se vería en pantalla. Esto es clave:
// muchos exports de reservas formatean la fecha como "DD-MM-AA" (año de 2
// dígitos) o con hora incluida, y ese texto no se puede volver a parsear de
// forma confiable — leer el número real de la celda elimina la ambigüedad
// por completo, sin importar el formato de visualización.
export function loadBookingsFromRows(rows2D) {
  const { headers, records } = tableFromRows(rows2D, BOOKING_COLUMN_ALIASES.alta);
  return loadBookingsFromTable(headers, records);
}

export function loadBookingsFromTable(headers, records) {
  const altaCol = findColumn(headers, BOOKING_COLUMN_ALIASES.alta);
  const entradaCol = findColumn(headers, BOOKING_COLUMN_ALIASES.fecha_entrada);
  if (!altaCol || !entradaCol) {
    throw new Error('No se encontraron las columnas de fecha de reserva ("Alta") y/o fecha de entrada. Revisa que el archivo sea un export de reservas.');
  }
  const hotelCol = findColumn(headers, BOOKING_COLUMN_ALIASES.hotel);
  const canalCol = findColumn(headers, BOOKING_COLUMN_ALIASES.canal);
  const paisCol = findColumn(headers, BOOKING_COLUMN_ALIASES.pais);
  const afiliadoCol = findColumn(headers, BOOKING_COLUMN_ALIASES.afiliado);
  const salidaCol = findColumn(headers, BOOKING_COLUMN_ALIASES.fecha_salida);

  // Orden de respaldo, calculado con todas las fechas del archivo — solo se
  // usa para las reservas cuya propia fecha de alta/entrada/salida no trae
  // ninguna pista (las tres con día ≤12). Cuando sí hay pista, se prioriza
  // siempre la evidencia de la propia reserva: así, si el archivo mezcla
  // formatos entre filas (por ejemplo, porque se armó pegando exports de
  // distintos momentos), cada reserva se interpreta con su propia evidencia
  // en vez de forzar una sola regla para todo el archivo.
  const globalOrder = detectOrderFromValues(
    records.flatMap((r) => [r[altaCol], r[entradaCol], salidaCol ? r[salidaCol] : null])
  ) || "DMY";

  let sawUnambiguousDMY = false;
  let sawUnambiguousMDY = false;

  const rows = records
    .filter((r) => r[altaCol] !== undefined && r[altaCol] !== "")
    .map((r) => {
      const rowValues = [r[altaCol], r[entradaCol]];
      if (salidaCol) rowValues.push(r[salidaCol]);
      const rowOrderDetected = detectOrderFromValues(rowValues);
      if (rowOrderDetected === "DMY") sawUnambiguousDMY = true;
      if (rowOrderDetected === "MDY") sawUnambiguousMDY = true;
      const rowOrder = rowOrderDetected || globalOrder;

      const altaDate = parseFlexibleDate(r[altaCol], rowOrder);
      const entradaDate = parseFlexibleDate(r[entradaCol], rowOrder);
      const salidaDate = salidaCol ? parseFlexibleDate(r[salidaCol], rowOrder) : null;
      const leadDays = altaDate && entradaDate ? daysBetween(altaDate, entradaDate) : null;
      const stayNights = entradaDate && salidaDate ? daysBetween(entradaDate, salidaDate) : null;
      return {
        hotel: hotelCol ? String(r[hotelCol]).trim() || "N/D" : "N/D",
        canal: canalCol ? String(r[canalCol]).trim() || "N/D" : "N/D",
        pais: paisCol ? String(r[paisCol]).trim() || "Sin dato" : "Sin dato",
        afiliado: afiliadoCol ? String(r[afiliadoCol]).trim() || "N/D" : "N/D",
        altaDate, entradaDate, salidaDate, leadDays, stayNights,
      };
    });

  if (!rows.length) {
    throw new Error('El archivo no trae filas con fecha de reserva ("Alta"). Revisa que sea un export de reservas.');
  }
  return { rows, dateOrder: globalOrder, mixedFormats: sawUnambiguousDMY && sawUnambiguousMDY };
}

export function summarizeBookingsByMarket(rows) {
  const groups = new Map();
  for (const r of rows) {
    const key = r.pais || "Sin dato";
    if (!groups.has(key)) groups.set(key, { mercado: key, reservas: 0, noches: 0 });
    const g = groups.get(key);
    g.reservas += 1;
    if (r.stayNights !== null && !Number.isNaN(r.stayNights) && r.stayNights >= 0) g.noches += r.stayNights;
  }
  return Array.from(groups.values()).sort((a, b) => b.reservas - a.reservas);
}

export const LEAD_TIME_BUCKETS = [
  { label: "0-7 días", min: 0, max: 7 },
  { label: "8-14 días", min: 8, max: 14 },
  { label: "15-30 días", min: 15, max: 30 },
  { label: "31-60 días", min: 31, max: 60 },
  { label: "61+ días", min: 61, max: Infinity },
];

export function summarizeLeadTime(rows) {
  const buckets = LEAD_TIME_BUCKETS.map((b) => ({ ...b, reservas: 0 }));
  let sinDato = 0;
  const valid = [];
  for (const r of rows) {
    if (r.leadDays === null || Number.isNaN(r.leadDays) || r.leadDays < 0) { sinDato += 1; continue; }
    valid.push(r.leadDays);
    const bucket = buckets.find((b) => r.leadDays >= b.min && r.leadDays <= b.max);
    if (bucket) bucket.reservas += 1;
  }
  const promedio = valid.length ? valid.reduce((a, b) => a + b, 0) / valid.length : null;
  return { buckets, sinDato, promedio, totalConDato: valid.length };
}

export function listBookingMarkets(rows) {
  return Array.from(new Set(rows.map((r) => r.pais))).sort((a, b) => a.localeCompare(b, "es"));
}

export function listBookingHotels(rows) {
  return Array.from(new Set(rows.map((r) => r.hotel))).sort((a, b) => a.localeCompare(b, "es"));
}

// Matriz mercado × mes de llegada — cada celda trae reservas y noches; cada
// mercado también trae su total y su promedio de noches por reserva. Se usa
// para el heatmap "Reservas, noches y promedio de noches por país".
export function summarizeByMarketAndMonth(rows) {
  const monthsSet = new Set();
  const cellMap = new Map(); // "mercado|mes" -> { reservas, noches }
  const marketTotals = new Map(); // mercado -> { reservas, noches }

  for (const r of rows) {
    if (!r.entradaDate) continue;
    const month = `${r.entradaDate.getFullYear()}-${String(r.entradaDate.getMonth() + 1).padStart(2, "0")}`;
    const market = r.pais || "Sin dato";
    const nights = r.stayNights !== null && !Number.isNaN(r.stayNights) && r.stayNights >= 0 ? r.stayNights : 0;

    monthsSet.add(month);

    const cellKey = market + "|" + month;
    if (!cellMap.has(cellKey)) cellMap.set(cellKey, { reservas: 0, noches: 0 });
    const cell = cellMap.get(cellKey);
    cell.reservas += 1;
    cell.noches += nights;

    if (!marketTotals.has(market)) marketTotals.set(market, { reservas: 0, noches: 0 });
    const total = marketTotals.get(market);
    total.reservas += 1;
    total.noches += nights;
  }

  const months = Array.from(monthsSet).sort();
  const markets = Array.from(marketTotals.entries())
    .map(([market, t]) => ({
      market,
      reservas: t.reservas,
      noches: t.noches,
      promNoches: t.reservas ? t.noches / t.reservas : 0,
      cells: months.map((month) => cellMap.get(market + "|" + month) || { reservas: 0, noches: 0 }),
    }))
    .sort((a, b) => b.reservas - a.reservas);

  return { months, markets };
}

// Año, mes (0-11) y día "de calendario" de una fecha de reserva. Las fechas que vienen de un
// serial de Excel se crean a medianoche UTC; leídas con los métodos locales, en un huso
// horario al oeste de UTC (Colombia, México…) caerían en el día anterior. Una fecha a
// medianoche UTC que no es medianoche local se lee con los métodos UTC; las demás (las que
// se crean con `new Date(año, mes, día)`) se leen con los métodos locales.
function calendarParts(d) {
  const utcMidnight = d.getUTCHours() === 0 && d.getUTCMinutes() === 0 && d.getUTCSeconds() === 0;
  const localMidnight = d.getHours() === 0 && d.getMinutes() === 0 && d.getSeconds() === 0;
  if (utcMidnight && !localMidnight) return { y: d.getUTCFullYear(), m: d.getUTCMonth(), day: d.getUTCDate() };
  return { y: d.getFullYear(), m: d.getMonth(), day: d.getDate() };
}

// Reservas por día del mes del check-in (fecha de entrada): una fila por mes de llegada y una
// columna por día (1 a 31). Sirve para ver en qué días del mes caen más check-ins. Con
// `dateField = "altaDate"` cuenta por la fecha en que se hizo la reserva.
export function summarizeBookingsByDayOfMonth(rows, dateField = "entradaDate") {
  const cellMap = new Map(); // "AAAA-MM" -> contadores de 31 días
  const dayTotals = new Array(31).fill(0);
  let total = 0;
  let sinFecha = 0;

  for (const r of rows) {
    const date = r[dateField];
    if (!date || Number.isNaN(date.getTime())) { sinFecha += 1; continue; }
    const { y, m, day } = calendarParts(date);
    const key = `${y}-${String(m + 1).padStart(2, "0")}`;
    if (!cellMap.has(key)) cellMap.set(key, new Array(31).fill(0));
    cellMap.get(key)[day - 1] += 1;
    dayTotals[day - 1] += 1;
    total += 1;
  }

  const months = Array.from(cellMap.keys()).sort().map((key) => {
    const [y, m] = key.split("-").map(Number);
    const counts = cellMap.get(key);
    return {
      month: key,
      daysInMonth: new Date(y, m, 0).getDate(), // m ya es 1-12: el día 0 del mes siguiente
      counts,
      total: counts.reduce((a, b) => a + b, 0),
    };
  });

  const firstHalf = dayTotals.slice(0, 15).reduce((a, b) => a + b, 0);
  const topDays = dayTotals
    .map((reservas, i) => ({ day: i + 1, reservas }))
    .filter((d) => d.reservas > 0)
    .sort((a, b) => b.reservas - a.reservas || a.day - b.day)
    .slice(0, 3);

  return {
    months,
    dayTotals,
    total,
    sinFecha,
    maxCell: Math.max(0, ...months.flatMap((mo) => mo.counts)),
    maxDayTotal: Math.max(0, ...dayTotals),
    firstHalfPct: total > 0 ? (firstHalf / total) * 100 : 0,
    topDays,
  };
}

// Índice = Date.getDay() (0 = domingo ... 6 = sábado).
const WEEKDAY_LABELS =["Dom", "Lun", "Mar", "Mié", "Jue", "Vie", "Sáb"];
const WEEKDAY_ORDER_MON_FIRST = [1, 2, 3, 4, 5, 6, 0];

export function summarizeArrivalsByWeekday(rows) {
  const counts = [0, 0, 0, 0, 0, 0, 0];
  let total = 0;
  for (const r of rows) {
    if (!r.entradaDate) continue;
    counts[r.entradaDate.getDay()] += 1;
    total += 1;
  }
  return WEEKDAY_ORDER_MON_FIRST.map((dayIdx) => ({
    day: WEEKDAY_LABELS[dayIdx],
    reservas: counts[dayIdx],
    pct: total > 0 ? (counts[dayIdx] / total) * 100 : 0,
  }));
}

// Comparativa de periodos para Bookings — mismo criterio que
// compareCampaignPeriods (Función 5): dos exports de reservas (periodo
// actual y periodo anterior), comparados por mercado y a nivel de cuenta.
// pctChange ya existe más arriba en este archivo (Comparativa de periodos
// de campañas) y se reusa aquí tal cual.
function bookingNights(r) {
  return r.stayNights !== null && !Number.isNaN(r.stayNights) && r.stayNights >= 0 ? r.stayNights : 0;
}

export function compareBookingPeriods(currentRows, previousRows) {
  const byMarketCurrent = summarizeBookingsByMarket(currentRows);
  const byMarketPrevious = summarizeBookingsByMarket(previousRows);
  const currMap = new Map(byMarketCurrent.map((m) => [m.mercado, m]));
  const prevMap = new Map(byMarketPrevious.map((m) => [m.mercado, m]));
  const allMarkets = new Set([...currMap.keys(), ...prevMap.keys()]);

  const markets = [...allMarkets].map((mercado) => {
    const curr = currMap.get(mercado) || { reservas: 0, noches: 0 };
    const prev = prevMap.get(mercado) || { reservas: 0, noches: 0 };
    return {
      mercado,
      current_reservas: curr.reservas,
      current_noches: curr.noches,
      previous_reservas: prev.reservas,
      previous_noches: prev.noches,
      delta_reservas: pctChange(prev.reservas, curr.reservas),
      delta_noches: pctChange(prev.noches, curr.noches),
    };
  }).sort((a, b) => b.current_reservas - a.current_reservas);

  const totalReservasCurrent = currentRows.length;
  const totalReservasPrevious = previousRows.length;
  const totalNochesCurrent = currentRows.reduce((s, r) => s + bookingNights(r), 0);
  const totalNochesPrevious = previousRows.reduce((s, r) => s + bookingNights(r), 0);
  const leadCurrent = summarizeLeadTime(currentRows);
  const leadPrevious = summarizeLeadTime(previousRows);
  const leadPrevMap = new Map(leadPrevious.buckets.map((b) => [b.label, b]));
  const leadBuckets = leadCurrent.buckets.map((b) => {
    const prev = leadPrevMap.get(b.label) || { reservas: 0 };
    return {
      label: b.label,
      current_reservas: b.reservas,
      previous_reservas: prev.reservas,
      delta: pctChange(prev.reservas, b.reservas),
    };
  });

  return {
    markets,
    lead_buckets: leadBuckets,
    total_reservas_current: totalReservasCurrent,
    total_reservas_previous: totalReservasPrevious,
    delta_reservas: pctChange(totalReservasPrevious, totalReservasCurrent),
    total_noches_current: totalNochesCurrent,
    total_noches_previous: totalNochesPrevious,
    delta_noches: pctChange(totalNochesPrevious, totalNochesCurrent),
    avg_noches_current: totalReservasCurrent > 0 ? totalNochesCurrent / totalReservasCurrent : null,
    avg_noches_previous: totalReservasPrevious > 0 ? totalNochesPrevious / totalReservasPrevious : null,
    lead_avg_current: leadCurrent.promedio,
    lead_avg_previous: leadPrevious.promedio,
    delta_lead: pctChange(leadPrevious.promedio, leadCurrent.promedio),
  };
}

// Datos de ejemplo — mezcla de fechas de alta/entrada pasadas y futuras
// respecto a cuando se generó este archivo, para que el gráfico "a futuro"
// siempre tenga datos que mostrar sin depender de subir un archivo real.
export const SAMPLE_BOOKINGS_CSV = `Alta,Hotel,Canal,Pais,Afiliado,Fecha entrada,Fecha salida
05/01/2026,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,20/02/2026,24/02/2026
12/01/2026,Estelar Playa Manzanillo,Directo,Estados Unidos,N/D,15/03/2026,20/03/2026
18/01/2026,Estelar Playa Manzanillo,Expedia,México,N/D,02/04/2026,06/04/2026
22/01/2026,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,10/04/2026,13/04/2026
30/01/2026,Estelar Playa Manzanillo,Agencia,España,Agencia Sol,25/04/2026,29/04/2026
04/02/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,18/05/2026,21/05/2026
10/02/2026,Estelar Playa Manzanillo,Booking.com,Argentina,N/D,05/06/2026,10/06/2026
15/02/2026,Estelar Playa Manzanillo,Expedia,Estados Unidos,N/D,20/06/2026,24/06/2026
21/02/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,01/07/2026,05/07/2026
02/03/2026,Estelar Playa Manzanillo,Booking.com,México,N/D,28/07/2026,31/07/2026
09/03/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,10/08/2026,15/08/2026
14/03/2026,Estelar Playa Manzanillo,Agencia,Brasil,Agencia Sol,18/08/2026,22/08/2026
20/03/2026,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,25/08/2026,28/08/2026
28/03/2026,Estelar Playa Manzanillo,Expedia,España,N/D,03/09/2026,07/09/2026
05/04/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,12/09/2026,16/09/2026
12/04/2026,Estelar Playa Manzanillo,Booking.com,Estados Unidos,N/D,20/09/2026,25/09/2026
19/04/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,05/10/2026,09/10/2026
26/04/2026,Estelar Playa Manzanillo,Agencia,Argentina,Agencia Sol,15/10/2026,19/10/2026
03/05/2026,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,22/10/2026,26/10/2026
10/05/2026,Estelar Playa Manzanillo,Expedia,México,N/D,08/11/2026,12/11/2026
17/05/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,20/11/2026,24/11/2026
24/05/2026,Estelar Playa Manzanillo,Booking.com,España,N/D,10/12/2026,15/12/2026
31/05/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,22/12/2026,28/12/2026
07/06/2026,Estelar Playa Manzanillo,Booking.com,Estados Unidos,N/D,15/01/2027,20/01/2027
14/06/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,05/02/2027,09/02/2027
21/06/2026,Estelar Playa Manzanillo,Expedia,Brasil,N/D,18/02/2027,22/02/2027
28/06/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,10/03/2027,14/03/2027
05/07/2026,Estelar Playa Manzanillo,Booking.com,México,N/D,25/08/2026,29/08/2026
08/07/2026,Estelar Playa Manzanillo,Directo,Colombia,N/D,30/07/2026,02/08/2026
10/07/2026,Estelar Playa Manzanillo,Agencia,Argentina,Agencia Sol,15/09/2026,19/09/2026`;

// Mismo hotel, periodo anterior (menos reservas, mezcla de mercados algo
// distinta) — solo para demostrar Comparar periodos de Bookings con un
// clic, sin depender de que el usuario tenga dos archivos reales a mano.
export const SAMPLE_BOOKINGS_CSV_PREVIOUS = `Alta,Hotel,Canal,Pais,Afiliado,Fecha entrada,Fecha salida
03/10/2025,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,20/11/2025,23/11/2025
09/10/2025,Estelar Playa Manzanillo,Directo,Colombia,N/D,02/12/2025,05/12/2025
15/10/2025,Estelar Playa Manzanillo,Expedia,Estados Unidos,N/D,10/12/2025,14/12/2025
20/10/2025,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,22/12/2025,27/12/2025
28/10/2025,Estelar Playa Manzanillo,Directo,México,N/D,08/01/2026,11/01/2026
02/11/2025,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,15/01/2026,18/01/2026
08/11/2025,Estelar Playa Manzanillo,Agencia,España,Agencia Sol,25/01/2026,29/01/2026
14/11/2025,Estelar Playa Manzanillo,Directo,Colombia,N/D,03/02/2026,06/02/2026
19/11/2025,Estelar Playa Manzanillo,Expedia,Argentina,N/D,14/02/2026,17/02/2026
25/11/2025,Estelar Playa Manzanillo,Booking.com,Colombia,N/D,22/02/2026,25/02/2026
01/12/2025,Estelar Playa Manzanillo,Directo,Colombia,N/D,05/03/2026,09/03/2026
06/12/2025,Estelar Playa Manzanillo,Booking.com,Brasil,N/D,15/03/2026,18/03/2026
12/12/2025,Estelar Playa Manzanillo,Agencia,Colombia,Agencia Sol,28/03/2026,31/03/2026
18/12/2025,Estelar Playa Manzanillo,Directo,Estados Unidos,N/D,10/04/2026,14/04/2026
23/12/2025,Estelar Playa Manzanillo,Expedia,México,N/D,20/04/2026,23/04/2026`;

// ---------------------------------------------------------------------------
// Función 7 — Proyección de ventas (regresión + estacionalidad)
//
// A diferencia del resto de la plataforma, esta función no parte de un
// export nativo de Google Ads — necesita un histórico de ingresos reales ya
// agregado por mes (mínimo 12 meses, idealmente 24+), típicamente exportado
// del PMS/sistema de reservas del hotel, no de Google Ads.
//
// Método: descomposición clásica multiplicativa (tendencia × estacionalidad),
// no un ARIMA/Holt-Winters completo — a propósito, para que el resultado sea
// explicable sin abrir una caja negra:
//   1. Regresión lineal (mínimos cuadrados) de ingresos vs. índice de tiempo
//      → tendencia.
//   2. Para cada mes real, ratio = ingreso real / tendencia en ese punto.
//   3. Índice estacional de cada mes calendario (ene-dic) = promedio de esos
//      ratios agrupados por mes calendario, normalizado para que el
//      promedio de los 12 índices sea 1.
//   4. Ajustado = tendencia × índice estacional del mes. Pronóstico futuro =
//      misma fórmula, extendiendo la tendencia hacia adelante.
// Con menos de 24 meses, el índice estacional de algunos meses se calcula
// con una sola observación (o ninguna, y ahí se usa 1 = sin ajuste) — la UI
// avisa cuando la calidad del dato histórico es baja.
// ---------------------------------------------------------------------------

const REVENUE_COLUMN_ALIASES = {
  period: ["Mes", "Periodo", "Período", "Fecha", "Month", "Period", "Date"],
  hotel: ["Hotel", "Propiedad", "Property"],
  revenue: ["Ingresos", "Ventas", "Venta", "Revenue", "Sales", "Total", "Ingreso"],
};

const SPANISH_MONTHS = {
  enero: 1, ene: 1, febrero: 2, feb: 2, marzo: 3, mar: 3, abril: 4, abr: 4,
  mayo: 5, may: 5, junio: 6, jun: 6, julio: 7, jul: 7, agosto: 8, ago: 8,
  septiembre: 9, setiembre: 9, sep: 9, sept: 9, octubre: 10, oct: 10,
  noviembre: 11, nov: 11, diciembre: 12, dic: 12,
};

// Interpreta un valor de periodo mensual en varios formatos comunes:
// "2024-01", "01/2024", "Enero 2024", "ene-24", o una fecha completa
// (DD/MM/AAAA, MM/DD/AAAA o AAAA-MM-DD — se usa el año y el mes, se
// descarta el día). Devuelve null si no reconoce el formato.
export function parseMonthPeriod(raw) {
  if (raw === null || raw === undefined) return null;
  const s = String(raw).trim();
  if (!s) return null;

  let m = s.match(/^(\d{4})[-\/](\d{1,2})$/);
  if (m) return { year: +m[1], month: +m[2] };

  m = s.match(/^(\d{1,2})[-\/](\d{4})$/);
  if (m) return { year: +m[2], month: +m[1] };

  m = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})/);
  if (m) return { year: +m[1], month: +m[2] };

  m = s.match(/^(\d{1,2})[\/-](\d{1,2})[\/-](\d{4})/);
  if (m) {
    const a = +m[1], b = +m[2], year = +m[3];
    // Convención regional día-mes-año, salvo que el primer grupo no pueda
    // ser un día (>12) — ahí se asume mes-día-año (formato US).
    const month = a > 12 ? b : (b > 12 ? a : b);
    return { year, month };
  }

  m = s.toLowerCase().match(/^([a-záéíóúñ]+)\.?[\s\-\/]+'?(\d{2,4})$/);
  if (m) {
    const monthNum = SPANISH_MONTHS[normalizeAccents(m[1])];
    if (monthNum) {
      let year = +m[2];
      if (year < 100) year += 2000;
      return { year, month: monthNum };
    }
  }
  return null;
}

// Filas { period: 'YYYY-MM', year, month, t (índice cronológico 0,1,2...),
// hotel, revenue }, ordenadas de más antigua a más reciente. Si el archivo
// trae más de una fila para el mismo mes/hotel (ej. varias sucursales
// exportadas por separado antes de consolidar), se suman.
export function loadRevenueHistory(text) {
  let parsed = locateHeaderAndParse(text, REVENUE_COLUMN_ALIASES.period);
  if (!parsed) parsed = textToTable(text);
  const { headers, records } = parsed;
  const periodCol = findColumn(headers, REVENUE_COLUMN_ALIASES.period);
  const revenueCol = findColumn(headers, REVENUE_COLUMN_ALIASES.revenue);
  if (!periodCol || !revenueCol) {
    throw new Error('No se encontraron las columnas de periodo/ingresos. Revisa que el archivo tenga una columna de mes (ej. "Mes" o "Periodo") y una de ingresos (ej. "Ingresos" o "Ventas").');
  }
  const hotelCol = findColumn(headers, REVENUE_COLUMN_ALIASES.hotel);

  const byKey = new Map();
  for (const r of records) {
    const parsedPeriod = parseMonthPeriod(r[periodCol]);
    if (!parsedPeriod || parsedPeriod.month < 1 || parsedPeriod.month > 12) continue;
    const revenue = toNumber(r[revenueCol]);
    if (Number.isNaN(revenue)) continue;
    const hotel = hotelCol ? String(r[hotelCol] || 'N/D') : 'N/D';
    const period = `${parsedPeriod.year}-${String(parsedPeriod.month).padStart(2, '0')}`;
    const key = `${hotel}::${period}`;
    const existing = byKey.get(key);
    if (existing) existing.revenue += revenue;
    else byKey.set(key, { period, year: parsedPeriod.year, month: parsedPeriod.month, hotel, revenue });
  }

  const rows = [...byKey.values()].sort((a, b) => (a.year - b.year) || (a.month - b.month));
  rows.forEach((r, i) => { r.t = i; });
  return rows;
}

export function listRevenueHotels(rows) {
  return [...new Set(rows.map((r) => r.hotel))].sort((a, b) => a.localeCompare(b));
}

// Regresión lineal simple (mínimos cuadrados) — y = intercept + slope*x.
function linearRegression(points) {
  const n = points.length;
  const sumX = points.reduce((s, p) => s + p.x, 0);
  const sumY = points.reduce((s, p) => s + p.y, 0);
  const sumXY = points.reduce((s, p) => s + p.x * p.y, 0);
  const sumXX = points.reduce((s, p) => s + p.x * p.x, 0);
  const denom = n * sumXX - sumX * sumX;
  const slope = denom !== 0 ? (n * sumXY - sumX * sumY) / denom : 0;
  const intercept = (sumY - slope * sumX) / n;
  return { slope, intercept };
}

export const MIN_MONTHS_FOR_FORECAST = 12;

// Backtest: se oculta el final del histórico, se proyecta y se compara contra
// lo que de verdad pasó. Necesita al menos 18 meses para ajustar y 3 para
// comparar. Más de 6 meses de prueba no aporta y le quita datos al ajuste.
export const BACKTEST_MIN_TRAIN = 18;
export const BACKTEST_MIN_HOLDOUT = 3;
export const BACKTEST_MAX_HOLDOUT = 6;
export const MIN_MONTHS_FOR_BACKTEST = BACKTEST_MIN_TRAIN + BACKTEST_MIN_HOLDOUT;

// Rango de la proyección: cubre ~80% de los casos (z = 1.2816). Con menos de
// 24 meses el error "dentro de la muestra" es engañosamente bajo (el modelo
// tiene casi tantos parámetros como datos), así que se aplica un piso.
export const FORECAST_INTERVAL_Z = 1.2816;
export const FORECAST_INTERVAL_LEVEL = 0.8;
export const SHORT_HISTORY_MONTHS = 24;
export const SHORT_HISTORY_MIN_REL_SD = 0.08;

const OUTLIER_MAD_MULT = 3;
const OUTLIER_MIN_REL_DEV = 0.15;

function fcMean(list) {
  return list.length ? list.reduce((s, v) => s + v, 0) / list.length : 0;
}

function fcMedian(list) {
  if (!list.length) return 0;
  const sorted = list.slice().sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

const fcMonthKey = (year, month) => year * 12 + (month - 1);
const fcPeriod = (year, month) => `${year}-${String(month).padStart(2, '0')}`;

// Descomposición multiplicativa por iteraciones: se ajusta la tendencia sobre
// la serie ya sin temporada, se recalcula la temporada contra esa tendencia, y
// se repite hasta que se estabiliza. Así la tendencia no queda sesgada por la
// temporada cuando el histórico no son años completos (la versión anterior
// ajustaba la tendencia sobre los datos crudos, una sola vez).
// points: [{ t, month, y }], con t = meses reales desde el primer mes.
function fitDecomposition(points) {
  let seasonal = new Array(13).fill(1);
  let slope = 0;
  let intercept = fcMean(points.map((p) => p.y));
  for (let iter = 0; iter < 50; iter++) {
    ({ slope, intercept } = linearRegression(points.map((p) => ({ x: p.t, y: p.y / seasonal[p.month] }))));
    const ratios = Array.from({ length: 13 }, () => []);
    points.forEach((p) => {
      const trend = intercept + slope * p.t;
      if (trend > 0) ratios[p.month].push(p.y / trend);
    });
    const raw = ratios.map((list) => (list.length ? fcMean(list) : 1));
    const avg = fcMean(raw.slice(1));
    const next = raw.map((v) => (avg > 0 ? v / avg : 1));
    let delta = 0;
    for (let m = 1; m <= 12; m++) delta = Math.max(delta, Math.abs(next[m] - seasonal[m]));
    seasonal = next;
    if (delta < 1e-7) break;
  }
  const counts = new Array(13).fill(0);
  points.forEach((p) => {
    if (intercept + slope * p.t > 0) counts[p.month] += 1;
  });
  return { slope, intercept, seasonal, counts };
}

const fcPredict = (model, t, month) => (model.intercept + model.slope * t) * model.seasonal[month];

// Dos formas de proyectar. "trend": tendencia lineal × temporada. "flat": sin
// tendencia — el nivel de los últimos 12 meses (ya sin temporada) × temporada.
// Con ventas muy cambiantes (un año de auge seguido de una caída), la tendencia
// lineal de toda la historia sobreestima; el nivel reciente acierta más.
export const SELECTION_MIN_ORIGINS = 3;
export const SELECTION_MARGIN = 0.95; // "sin tendencia" gana solo si acierta al menos 5% mejor
const ROLLING_HORIZON = 6;
const FLAT_LEVEL_MONTHS = 12;

function fitFlat(points) {
  const base = fitDecomposition(points);
  const recent = points.slice(-FLAT_LEVEL_MONTHS);
  const level = fcMean(recent.map((p) => p.y / base.seasonal[p.month]));
  return { slope: 0, intercept: level, seasonal: base.seasonal, counts: base.counts, kind: 'flat' };
}

const fitByKind = (points, kind) => (kind === 'flat' ? fitFlat(points) : { ...fitDecomposition(points), kind: 'trend' });

function errorMetrics(list) {
  if (!list.length) return null;
  const withNaive = list.filter((x) => x.naiveErr !== null);
  const mape = fcMean(list.map((x) => Math.abs(x.err)));
  const naiveMape = withNaive.length ? fcMean(withNaive.map((x) => Math.abs(x.naiveErr))) : null;
  const modelOnNaive = withNaive.length ? fcMean(withNaive.map((x) => Math.abs(x.err))) : null;
  return {
    count: list.length, mape,
    relRmse: Math.sqrt(fcMean(list.map((x) => x.err * x.err))),
    naiveMape, naiveMonths: withNaive.length,
    beatsNaive: naiveMape !== null && modelOnNaive !== null ? modelOnNaive < naiveMape : null,
  };
}

// Prueba hacia atrás repetida: se entrena con los primeros k meses y se
// proyectan los siguientes (hasta 6), para cada k posible. Un solo corte
// depende demasiado de qué meses cayeron al final; varios cortes dan un error
// más estable, y sirven para elegir con o sin tendencia y calibrar el rango.
function runRolling(points) {
  const n = points.length;
  const firstOrigin = BACKTEST_MIN_TRAIN;
  const lastOrigin = n - BACKTEST_MIN_HOLDOUT;
  if (lastOrigin < firstOrigin) return null;
  const actualByKey = new Map(points.map((p) => [p.key, p.y]));
  const acc = { trend: [], flat: [] };
  for (let k = firstOrigin; k <= lastOrigin; k++) {
    const train = points.slice(0, k);
    const test = points.slice(k, k + ROLLING_HORIZON);
    for (const kind of ['trend', 'flat']) {
      const model = fitByKind(train, kind);
      test.forEach((p) => {
        if (!(p.y > 0)) return;
        const predicted = Math.max(0, fcPredict(model, p.t, p.month));
        const naive = actualByKey.has(p.key - 12) ? actualByKey.get(p.key - 12) : null;
        acc[kind].push({ err: (predicted - p.y) / p.y, naiveErr: naive !== null ? (naive - p.y) / p.y : null });
      });
    }
  }
  return { origins: lastOrigin - firstOrigin + 1, trend: errorMetrics(acc.trend), flat: errorMetrics(acc.flat) };
}

// Proyecta los últimos meses sin verlos y los compara con lo real. También
// compara contra el método simple "igual que el mismo mes del año pasado",
// para saber si el modelo de verdad aporta algo.
function runBacktest(points, kind = 'trend') {
  const n = points.length;
  if (n < MIN_MONTHS_FOR_BACKTEST) return null;
  const holdout = Math.min(BACKTEST_MAX_HOLDOUT, n - BACKTEST_MIN_TRAIN);
  const train = points.slice(0, n - holdout);
  const test = points.slice(n - holdout);
  const model = fitByKind(train, kind);
  const actualByKey = new Map(points.map((p) => [p.key, p.y]));

  const rows = test.map((p) => {
    const predicted = Math.max(0, fcPredict(model, p.t, p.month));
    const naive = actualByKey.has(p.key - 12) ? actualByKey.get(p.key - 12) : null;
    return {
      period: p.period, year: p.year, month: p.month,
      actual: p.y, predicted, naive,
      errPct: p.y > 0 ? (predicted - p.y) / p.y : null,
    };
  });

  const measurable = rows.filter((r) => r.errPct !== null);
  const mape = fcMean(measurable.map((r) => Math.abs(r.errPct)));
  const relRmse = Math.sqrt(fcMean(measurable.map((r) => r.errPct * r.errPct)));
  const totalActual = rows.reduce((s, r) => s + r.actual, 0);
  const totalPredicted = rows.reduce((s, r) => s + r.predicted, 0);
  const totalErrPct = totalActual > 0 ? (totalPredicted - totalActual) / totalActual : null;

  const comparable = measurable.filter((r) => r.naive !== null);
  const naiveMape = comparable.length ? fcMean(comparable.map((r) => Math.abs((r.naive - r.actual) / r.actual))) : null;
  const modelMapeComparable = comparable.length ? fcMean(comparable.map((r) => Math.abs(r.errPct))) : null;
  return {
    holdout, rows, mape, relRmse, totalErrPct,
    naiveMape, naiveMonths: comparable.length,
    beatsNaive: naiveMape !== null && modelMapeComparable !== null ? modelMapeComparable < naiveMape : null,
  };
}

// rows: salida de loadRevenueHistory ya filtrada a un solo hotel y ordenada
// cronológicamente. El tiempo se calcula con el mes calendario real (no con el
// número de fila), así que un mes faltante en el archivo no corre la tendencia
// ni la temporada. monthsAhead: cuántos meses futuros proyectar.
// opts.today: fecha de referencia (por defecto hoy) — el mes en curso y
// cualquier mes posterior se descartan porque todavía no están completos.
// opts.excludePeriods: ['2024-03', ...] meses reales que se conservan en la
// gráfica pero no entran al ajuste (evento puntual, cierre, remodelación).
export function computeSeasonalForecast(rows, monthsAhead, opts = {}) {
  const today = opts.today || new Date();
  const currentKey = fcMonthKey(today.getFullYear(), today.getMonth() + 1);
  const excludeSet = new Set(opts.excludePeriods || []);

  const sorted = rows.slice().sort((a, b) => (a.year - b.year) || (a.month - b.month));
  const excludedPartial = sorted.filter((r) => fcMonthKey(r.year, r.month) >= currentKey).map((r) => r.period);
  const complete = sorted.filter((r) => fcMonthKey(r.year, r.month) < currentKey);
  if (!complete.length) {
    throw new Error('Todos los meses del archivo son del mes en curso o posteriores; se necesitan meses ya cerrados.');
  }

  const key0 = fcMonthKey(complete[0].year, complete[0].month);
  const history = complete.map((r) => ({
    ...r,
    key: fcMonthKey(r.year, r.month),
    t: fcMonthKey(r.year, r.month) - key0,
    excluded: excludeSet.has(r.period),
  }));
  const lastKey = history[history.length - 1].key;

  const missingPeriods = [];
  const presentKeys = new Set(history.map((h) => h.key));
  for (let k = key0; k <= lastKey; k++) {
    if (!presentKeys.has(k)) missingPeriods.push(fcPeriod(Math.floor(k / 12), (k % 12) + 1));
  }

  const points = history.filter((h) => !h.excluded)
    .map((h) => ({ key: h.key, t: h.t, month: h.month, year: h.year, period: h.period, y: h.revenue }));
  if (points.length < MIN_MONTHS_FOR_FORECAST) {
    const extra = history.length > points.length ? ` (${history.length - points.length} excluido(s) del modelo)` : '';
    throw new Error(`Se necesitan al menos ${MIN_MONTHS_FOR_FORECAST} meses de ventas para proyectar; este archivo tiene ${points.length}${extra}. Con 24 o más la proyección es mucho más confiable.`);
  }

  const model = fitDecomposition(points);
  const { slope, intercept, seasonal } = model;
  const seasonalIndex = {};
  for (let m = 1; m <= 12; m++) seasonalIndex[m] = seasonal[m];
  const monthsWithLowSample = [...Array(12).keys()].map((i) => i + 1).filter((m) => model.counts[m] < 2);

  history.forEach((h) => { h.fitted = fcPredict(model, h.t, h.month); });

  // Error relativo (contra el valor ajustado) de los meses que sí entran al modelo.
  const relErrors = history.filter((h) => !h.excluded && h.fitted > 0).map((h) => ({ h, e: (h.revenue - h.fitted) / h.fitted }));
  const distinctMonths = new Set(points.map((p) => p.month)).size;
  const dof = Math.max(1, points.length - (distinctMonths + 2));
  const inSampleRelSd = Math.sqrt(relErrors.reduce((s, r) => s + r.e * r.e, 0) / dof);
  const meanAbsPctError = fcMean(history.filter((h) => !h.excluded && h.revenue > 0).map((h) => Math.abs(h.revenue - h.fitted) / h.revenue));
  const meanRevenue = fcMean(points.map((p) => p.y));
  const ssTot = points.reduce((s, p) => s + (p.y - meanRevenue) ** 2, 0);
  const ssRes = history.filter((h) => !h.excluded).reduce((s, h) => s + (h.revenue - h.fitted) ** 2, 0);
  const r2 = ssTot > 0 ? 1 - ssRes / ssTot : 0;

  // Meses que se desvían mucho del modelo: pueden ser un evento puntual que
  // distorsiona la temporada. Se avisan, no se excluyen solos. Un mes muy
  // atípico arrastra el índice de su mes calendario y hace parecer atípicos a
  // los mismos meses de otros años; por eso se marca el peor, se reajusta sin
  // él y solo se conservan los que siguen desviados.
  const mad = fcMedian(relErrors.map((r) => Math.abs(r.e))) * 1.4826;
  const devThreshold = Math.max(OUTLIER_MIN_REL_DEV, OUTLIER_MAD_MULT * mad);
  const outliers = [];
  let candidates = points.slice();
  for (let round = 0; round < 5 && candidates.length >= MIN_MONTHS_FOR_FORECAST; round++) {
    const m = round === 0 ? model : fitDecomposition(candidates);
    const devs = candidates
      .map((p) => ({ p, f: fcPredict(m, p.t, p.month) }))
      .filter((d) => d.f > 0)
      .map((d) => ({ ...d, e: (d.p.y - d.f) / d.f }));
    const worst = devs.reduce((w, d) => (!w || Math.abs(d.e) > Math.abs(w.e) ? d : w), null);
    if (!worst || Math.abs(worst.e) <= devThreshold) break;
    outliers.push({ period: worst.p.period, year: worst.p.year, month: worst.p.month, revenue: worst.p.y, fitted: worst.f, devPct: worst.e });
    candidates = candidates.filter((p) => p !== worst.p);
  }

  // Varias pruebas hacia atrás: eligen entre proyectar con o sin tendencia y
  // calibran el rango con el error de verdad del método elegido.
  const rolling = runRolling(points);
  const canSelect = rolling && rolling.origins >= SELECTION_MIN_ORIGINS && rolling.trend && rolling.flat;
  const kind = canSelect && rolling.flat.mape < rolling.trend.mape * SELECTION_MARGIN ? 'flat' : 'trend';
  const forecastModel = kind === 'flat' ? fitFlat(points) : model;
  const backtest = runBacktest(points, kind);
  const chosenRolling = rolling ? rolling[kind] : null;

  let relSd = kind === 'trend' ? inSampleRelSd : 0;
  let intervalSource = 'ajuste';
  let floorApplied = false;
  if (chosenRolling && chosenRolling.relRmse > relSd) { relSd = chosenRolling.relRmse; intervalSource = 'pruebas'; }
  else if (!chosenRolling && backtest && backtest.relRmse > relSd) { relSd = backtest.relRmse; intervalSource = 'pruebas'; }
  if (points.length < SHORT_HISTORY_MONTHS && relSd < SHORT_HISTORY_MIN_REL_SD) { relSd = SHORT_HISTORY_MIN_REL_SD; floorApplied = true; }

  // Intervalo de predicción de la regresión: con tendencia, se ensancha cuanto
  // más lejos del centro del histórico cae el mes; sin tendencia es constante.
  const n = points.length;
  const tBar = fcMean(points.map((p) => p.t));
  const sxx = points.reduce((s, p) => s + (p.t - tBar) ** 2, 0);

  const actualByKey = new Map(history.map((h) => [h.key, h.revenue]));
  const forecast = [];
  for (let i = 1; i <= monthsAhead; i++) {
    const key = lastKey + i;
    const year = Math.floor(key / 12);
    const month = (key % 12) + 1;
    const t = key - key0;
    const value = Math.max(0, fcPredict(forecastModel, t, month));
    const se = relSd * Math.sqrt(kind === 'flat' ? 1 + 1 / FLAT_LEVEL_MONTHS : 1 + 1 / n + (sxx > 0 ? (t - tBar) ** 2 / sxx : 0));
    const half = FORECAST_INTERVAL_Z * se * value;
    const prior = actualByKey.has(key - 12) ? actualByKey.get(key - 12) : null;
    forecast.push({
      period: fcPeriod(year, month), year, month, t, value,
      low: Math.max(0, value - half),
      high: value + half,
      prior,
      yoyPct: prior !== null && prior > 0 ? value / prior - 1 : null,
    });
  }

  const compared = forecast.filter((f) => f.prior !== null && f.prior > 0);
  const yoyForecast = compared.reduce((s, f) => s + f.value, 0);
  const yoyPrior = compared.reduce((s, f) => s + f.prior, 0);
  const yoy = {
    monthsCompared: compared.length,
    forecastTotal: yoyForecast,
    priorTotal: yoyPrior,
    pct: yoyPrior > 0 ? yoyForecast / yoyPrior - 1 : null,
  };

  return {
    history, forecast, seasonalIndex, monthsWithLowSample,
    slope, intercept, r2, mape: meanAbsPctError, relSd,
    monthsOfHistory: history.length,
    monthsUsed: points.length,
    missingPeriods, excludedPartial,
    excludedPeriods: history.filter((h) => h.excluded).map((h) => h.period),
    outliers, backtest, yoy,
    // Método elegido y su error medido en varias pruebas hacia atrás.
    method: {
      kind, auto: !!canSelect,
      trendMape: rolling && rolling.trend ? rolling.trend.mape : null,
      flatMape: rolling && rolling.flat ? rolling.flat.mape : null,
      origins: rolling ? rolling.origins : 0,
    },
    rolling: chosenRolling ? { origins: rolling.origins, ...chosenRolling } : null,
    interval: { level: FORECAST_INTERVAL_LEVEL, source: intervalSource, floorApplied },
  };
}

// 30 meses (2023-01 a 2025-06) de ingresos mensuales sintéticos con
// estacionalidad de hotel de playa (alta en dic-mar, baja en sep-oct) y
// ~8.7%/año de crecimiento — para poder probar la Función 7 con un clic.
export const SAMPLE_REVENUE_CSV = `Mes,Hotel,Ingresos
2023-01,Estelar Playa Manzanillo,250290000
2023-02,Estelar Playa Manzanillo,222043000
2023-03,Estelar Playa Manzanillo,212007000
2023-04,Estelar Playa Manzanillo,167632000
2023-05,Estelar Playa Manzanillo,141596000
2023-06,Estelar Playa Manzanillo,156846000
2023-07,Estelar Playa Manzanillo,214721000
2023-08,Estelar Playa Manzanillo,192504000
2023-09,Estelar Playa Manzanillo,123715000
2023-10,Estelar Playa Manzanillo,136847000
2023-11,Estelar Playa Manzanillo,151315000
2023-12,Estelar Playa Manzanillo,274819000
2024-01,Estelar Playa Manzanillo,269501000
2024-02,Estelar Playa Manzanillo,238967000
2024-03,Estelar Playa Manzanillo,235082000
2024-04,Estelar Playa Manzanillo,187963000
2024-05,Estelar Playa Manzanillo,152450000
2024-06,Estelar Playa Manzanillo,168818000
2024-07,Estelar Playa Manzanillo,224489000
2024-08,Estelar Playa Manzanillo,222259000
2024-09,Estelar Playa Manzanillo,129136000
2024-10,Estelar Playa Manzanillo,148795000
2024-11,Estelar Playa Manzanillo,166206000
2024-12,Estelar Playa Manzanillo,298813000
2025-01,Estelar Playa Manzanillo,290158000
2025-02,Estelar Playa Manzanillo,265188000
2025-03,Estelar Playa Manzanillo,253126000
2025-04,Estelar Playa Manzanillo,202310000
2025-05,Estelar Playa Manzanillo,164119000
2025-06,Estelar Playa Manzanillo,192923000`;

// ---------------------------------------------------------------------------
// Inversión necesaria para la venta proyectada (extensión de Función 7)
//
// cesar aclaró dos cosas antes de construir esto: (1) la inversión no es
// solo Google Ads, hay más canales pagados; (2) los ingresos tampoco vienen
// de un solo canal de venta. Por eso este cálculo no intenta atribuir
// ingresos a un canal específico — usa un ROAS histórico "combinado" (toda
// la inversión pagada vs. todo el ingreso del hotel en los meses donde hay
// ambos datos) y lo aplica a la venta proyectada. Es una simplificación
// deliberada (confirmada con cesar como el método preferido, frente a un
// modelo de rendimientos decrecientes) — asume que la eficiencia histórica
// se mantiene igual hacia adelante.
// ---------------------------------------------------------------------------

const INVESTMENT_COLUMN_ALIASES = {
  period: ["Mes", "Periodo", "Período", "Fecha", "Month", "Period", "Date"],
  channel: ["Canal", "Channel"],
  investment: ["Inversión", "Inversion", "Gasto", "Investment", "Spend", "Costo"],
};

// Filas { period: 'YYYY-MM', year, month, investment }, sumando todos los
// canales de un mismo mes (el cálculo de ROAS combinado no necesita el
// desglose por canal, solo el total pagado de ese mes).
export function loadInvestmentHistory(text) {
  let parsed = locateHeaderAndParse(text, INVESTMENT_COLUMN_ALIASES.period);
  if (!parsed) parsed = textToTable(text);
  const { headers, records } = parsed;
  const periodCol = findColumn(headers, INVESTMENT_COLUMN_ALIASES.period);
  const investmentCol = findColumn(headers, INVESTMENT_COLUMN_ALIASES.investment);
  if (!periodCol || !investmentCol) {
    throw new Error('No se encontraron las columnas de periodo/inversión. Revisa que el archivo tenga una columna de mes (ej. "Mes") y una de inversión (ej. "Inversión" o "Gasto").');
  }

  const byPeriod = new Map();
  for (const r of records) {
    const parsedPeriod = parseMonthPeriod(r[periodCol]);
    if (!parsedPeriod || parsedPeriod.month < 1 || parsedPeriod.month > 12) continue;
    const investment = toNumber(r[investmentCol]);
    if (Number.isNaN(investment)) continue;
    const period = `${parsedPeriod.year}-${String(parsedPeriod.month).padStart(2, '0')}`;
    const existing = byPeriod.get(period);
    if (existing) existing.investment += investment;
    else byPeriod.set(period, { period, year: parsedPeriod.year, month: parsedPeriod.month, investment });
  }
  return [...byPeriod.values()].sort((a, b) => (a.year - b.year) || (a.month - b.month));
}

export const MIN_MONTHS_OVERLAP_FOR_ROAS = 3;

// Con más de 12 meses en común, el ROAS "reciente" usa solo los últimos 12:
// la eficiencia de hace dos o tres años rara vez es la de hoy. El ROAS
// "histórico" usa todos los meses en común. Con 12 o menos, ambos coinciden.
export const ROAS_RECENT_MONTHS = 12;

// revenueHistory: `history` de computeSeasonalForecast (o cualquier arreglo
// con period/revenue). investmentRows: salida de loadInvestmentHistory.
// forecastRows: `forecast` de computeSeasonalForecast.
// opts.window: 'recent' (por defecto) o 'all'.
export function computeRequiredInvestment(revenueHistory, investmentRows, forecastRows, opts = {}) {
  const investByPeriod = new Map(investmentRows.map((r) => [r.period, r.investment]));
  const overlap = revenueHistory
    .filter((r) => investByPeriod.has(r.period) && investByPeriod.get(r.period) > 0)
    .map((r) => ({ period: r.period, revenue: r.revenue, investment: investByPeriod.get(r.period) }))
    .sort((a, b) => (a.period < b.period ? -1 : a.period > b.period ? 1 : 0));

  if (overlap.length < MIN_MONTHS_OVERLAP_FOR_ROAS) {
    throw new Error(`Se necesitan al menos ${MIN_MONTHS_OVERLAP_FOR_ROAS} meses en común entre el histórico de ingresos y el de inversión para calcular un ROAS combinado — hay ${overlap.length}.`);
  }

  const roasOf = (list) => {
    const inv = list.reduce((s, o) => s + o.investment, 0);
    return inv > 0 ? list.reduce((s, o) => s + o.revenue, 0) / inv : null;
  };
  const recentAvailable = overlap.length > ROAS_RECENT_MONTHS;
  const recentList = recentAvailable ? overlap.slice(-ROAS_RECENT_MONTHS) : overlap;
  const roasAll = roasOf(overlap);
  const roasRecent = roasOf(recentList);
  const windowUsed = opts.window === 'all' || !recentAvailable ? 'all' : 'recent';
  const blendedRoas = windowUsed === 'recent' ? roasRecent : roasAll;

  const forecastWithInvestment = forecastRows.map((f) => ({
    ...f,
    investmentNeeded: blendedRoas ? f.value / blendedRoas : null,
  }));
  const totalInvestmentNeeded = forecastWithInvestment.reduce((s, f) => s + (f.investmentNeeded || 0), 0);

  return {
    blendedRoas, roasAll, roasRecent, recentAvailable, windowUsed,
    overlapMonths: overlap.length,
    roasMonths: windowUsed === 'recent' ? recentList.length : overlap.length,
    forecastWithInvestment, totalInvestmentNeeded,
  };
}

// ---------------------------------------------------------------------------
// Meta de crecimiento (extensión de Función 7) — un gerente puede pedir
// "quiero crecer X% los próximos meses". El X% se SUMA A LA PROYECCIÓN del
// modelo: meta = proyección × (1 + X%). (Hasta 2026-11-10 se medía contra el
// mismo mes del año pasado; cesar lo corrigió: la meta es crecer X% por
// encima de lo que el modelo espera "si nada cambia".) La comparación contra
// el año pasado se conserva como dato informativo.
// ---------------------------------------------------------------------------

// history: `history` de computeSeasonalForecast (meses reales). forecastRows:
// `forecast` de computeSeasonalForecast. growthPct: número, ej. 20 para +20%.
export function computeGrowthGoal(history, forecastRows, growthPct) {
  const byPeriod = new Map(history.map((r) => [r.period, r.revenue]));
  const factor = 1 + growthPct / 100;

  let monthsWithoutPrior = 0;
  const forecastWithGoal = forecastRows.map((f) => {
    const goal = f.value * factor;
    const priorRevenue = byPeriod.get(`${f.year - 1}-${String(f.month).padStart(2, '0')}`);
    if (priorRevenue === undefined || !(priorRevenue > 0)) monthsWithoutPrior += 1;
    return {
      ...f, goal, gap: goal - f.value,
      goalVsPriorPct: priorRevenue > 0 ? goal / priorRevenue - 1 : null,
    };
  });

  const totalGoal = forecastWithGoal.reduce((s, f) => s + f.goal, 0);
  const totalProjection = forecastWithGoal.reduce((s, f) => s + f.value, 0);
  // Contra el año pasado solo se comparan los meses que tienen su equivalente.
  const comparable = forecastWithGoal.filter((f) => f.goalVsPriorPct !== null);
  const goalOnComparable = comparable.reduce((s, f) => s + f.goal, 0);
  const projectionOnComparable = comparable.reduce((s, f) => s + f.value, 0);
  const priorOnComparable = comparable.reduce((s, f) => s + f.prior, 0);
  return {
    forecastWithGoal, totalGoal, totalProjection,
    gapTotal: totalGoal - totalProjection,
    monthsWithoutPrior,
    goalVsPriorPct: priorOnComparable > 0 ? goalOnComparable / priorOnComparable - 1 : null,
    projectionVsPriorPct: priorOnComparable > 0 ? projectionOnComparable / priorOnComparable - 1 : null,
  };
}

// Mismos 30 meses del ejemplo de ingresos, con una inversión mensual
// sintética en torno a un ROAS combinado ~510% (con algo de ruido propio,
// no perfectamente correlacionado con la estacionalidad de ingresos, para
// que sea un dataset de ejemplo realista y no una copia escalada).
export const SAMPLE_INVESTMENT_CSV = `Mes,Inversión
2023-01,46132000
2023-02,45715000
2023-03,40323000
2023-04,35498000
2023-05,25820000
2023-06,31369000
2023-07,40418000
2023-08,40011000
2023-09,24500000
2023-10,25491000
2023-11,30856000
2023-12,52808000
2024-01,54429000
2024-02,44513000
2024-03,47016000
2024-04,35750000
2024-05,31686000
2024-06,31115000
2024-07,44458000
2024-08,43144000
2024-09,26587000
2024-10,27133000
2024-11,33241000
2024-12,57419000
2025-01,59170000
2025-02,49918000
2025-03,50129000
2025-04,40859000
2025-05,30571000
2025-06,38585000`;
