/* 94588 Cars — front-end logic. No frameworks, no build step, no mock data. */
(function () {
  "use strict";

  const API = {
    meta: "data/meta.json",
    cars: "data/cars.json",
    lastChecked: "data/last_checked.json",
    watchlist: "/api/watchlist",
    refresh: "/api/refresh",
    refreshStatus: "/api/refresh/status"
  };

  // GitHub Pages (and any other static host) has no local API. Localhost keeps
  // the Mac server for watchlist writes and on-demand refreshes.
  const STATIC_MODE = !(location.hostname === "localhost" || location.hostname === "127.0.0.1" || location.hostname === "::1");
  const WATCH_STORAGE_KEY = "cars94588.watchlist.v1";

  const PAGE_SIZE_ALL = 24;
  const PAGE_SIZE_BEST = 15;
  const DEFAULT_BRAND_LIST = Object.freeze([
    "Toyota", "Honda", "Hyundai", "Kia", "Nissan", "Mazda",
    "Subaru", "Chevrolet", "Ford", "Volkswagen", "Mitsubishi"
  ]);
  const DEFAULT_FILTERS = Object.freeze({
    q: "",
    make: "",
    model: "",
    yearMin: "2024",
    yearMax: "2027",
    priceMin: "",
    priceMax: "",
    mileageMin: "",
    mileageMax: "",
    body: "",
    condition: "",
    fuel: "",
    drivetrain: "",
    dealer: "",
    maxDistance: 100
  });

  function freshDefaultFilters() {
    return Object.assign({}, DEFAULT_FILTERS, { brands: DEFAULT_BRAND_LIST.slice() });
  }

  function isDefaultBrandSelection(brands) {
    if (!Array.isArray(brands) || brands.length !== DEFAULT_BRAND_LIST.length) return false;
    const set = new Set(brands);
    return DEFAULT_BRAND_LIST.every((brand) => set.has(brand));
  }

  const NUMBER_INPUT_KEYS = {
    "filter-year-min": "yearMin",
    "filter-year-max": "yearMax",
    "filter-price-min": "priceMin",
    "filter-price-max": "priceMax",
    "filter-mileage-min": "mileageMin",
    "filter-mileage-max": "mileageMax"
  };

  const SELECT_KEYS = {
    "filter-make": "make",
    "filter-model": "model",
    "filter-body": "body",
    "filter-fuel": "fuel",
    "filter-drivetrain": "drivetrain",
    "filter-dealer": "dealer"
  };

  const state = {
    view: "all",
    cars: [],
    meta: null,
    watchItems: [],
    watchKeys: new Set(),
    watchLoaded: false,
    watchError: null,
    watchLoading: false,
    watchPending: new Set(),
    filters: freshDefaultFilters(),
    sort: "price_asc",
    page: 1,
    loading: true,
    error: null,
    searchIndex: new Map(),
    refreshBusy: false,
    refreshStarting: false,
    pollTimer: null,
    pollFailures: 0,
    modalKey: null,
    modalCloseTimer: null,
    lastFocused: null,
    initializing: false
  };

  const refs = {};
  let filterRenderTimer = null;

  /* ------------------------------------------------------------------------
     Small helpers
     ------------------------------------------------------------------------ */

  const $ = (id) => document.getElementById(id);

  const ESC_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

  function esc(value) {
    return String(value === null || value === undefined ? "" : value).replace(/[&<>"']/g, (ch) => ESC_MAP[ch]);
  }

  function hasNumber(value) {
    return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
  }

  function safeUrl(value) {
    if (typeof value !== "string" || !value.trim()) return null;
    try {
      const url = new URL(value.trim(), window.location.origin);
      if (url.protocol === "http:" || url.protocol === "https:") return url.href;
    } catch (error) { /* invalid URL */ }
    return null;
  }

  function phoneDigits(value) {
    if (typeof value !== "string") return null;
    const digits = value.replace(/[^\d+]/g, "");
    return digits.replace(/\D/g, "").length >= 7 ? digits : null;
  }

  function debounce(fn, wait) {
    let timer = null;
    return function () {
      const args = arguments;
      clearTimeout(timer);
      timer = setTimeout(() => fn.apply(null, args), wait);
    };
  }

  function prefersReducedMotion() {
    return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function fmtPrice(value) {
    if (!hasNumber(value)) return "Not listed";
    return "$" + Math.round(Number(value)).toLocaleString("en-US");
  }

  function fmtNumber(value) {
    if (!hasNumber(value)) return "—";
    return Number(value).toLocaleString("en-US");
  }

  function fmtMiles(value) {
    if (!hasNumber(value)) return "Not listed";
    return Math.round(Number(value)).toLocaleString("en-US") + " mi";
  }

  function fmtDistance(value) {
    if (!hasNumber(value)) return "Not listed";
    const n = Number(value);
    const rounded = Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(1);
    return rounded + " mi";
  }

  function conditionText(value) {
    if (value === "new") return "New";
    if (value === "used") return "Used";
    if (value === "cpo") return "CPO";
    return "Not listed";
  }

  function titleCase(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/[_-]+/g, " ")
      .replace(/\b\w/g, (ch) => ch.toUpperCase())
      .trim();
  }

  function sourceDisplayName(id) {
    const sources = state.meta && Array.isArray(state.meta.sources) ? state.meta.sources : [];
    const hit = sources.find((source) => source && source.id === id);
    return hit && hit.name ? hit.name : titleCase(id || "");
  }

  function carTitle(car) {
    if (!car) return "Vehicle";
    const parts = [car.year, car.make, car.model].filter((part) => part !== null && part !== undefined && String(part).trim() !== "");
    return parts.length ? parts.join(" ") : "Vehicle";
  }

  function dealerLabel(car) {
    if (!car) return "Showroom not listed";
    if (car.dealer_name) return car.dealer_name;
    return "Showroom not listed";
  }

  function carPhotos(car) {
    const out = [];
    const seen = new Set();
    const add = (value) => {
      const url = safeUrl(value);
      if (url && !seen.has(url)) { seen.add(url); out.push(url); }
    };
    if (car) add(car.photo_url);
    if (car && Array.isArray(car.photos)) car.photos.forEach(add);
    return out.slice(0, 12);
  }

  function carFeatures(car) {
    const raw = car && Array.isArray(car.features) ? car.features : (car && Array.isArray(car.options) ? car.options : []);
    const out = [];
    const seen = new Set();
    raw.forEach((entry) => {
      const text = typeof entry === "string" ? entry : (entry && entry.name ? entry.name : "");
      const clean = String(text || "").replace(/\s+/g, " ").trim();
      const key = clean.toLowerCase();
      if (clean && !seen.has(key)) { seen.add(key); out.push(clean); }
    });
    return out;
  }

  function carAddress(car) {
    if (!car) return "";
    const street = String(car.address || "").replace(/\s*,\s*,+/g, ", ").replace(/\s+/g, " ").trim().replace(/,$/, "");
    const cityStateZip = [car.city, [car.state, car.zip].filter(Boolean).join(" ")].filter(Boolean).join(", ");
    if (!street) return cityStateZip;
    if (!cityStateZip) return street;
    const norm = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    if (car.city && car.zip && norm(street).includes(norm(car.city)) && norm(street).includes(norm(car.zip))) return street;
    return street + ", " + cityStateZip;
  }

  function isListingSiteUrl(value) {
    const url = safeUrl(value);
    if (!url) return true;
    let host = "";
    try { host = new URL(url).hostname.toLowerCase().replace(/^www\./, ""); } catch (error) { return true; }
    const skip = ["ford.com", "smartpath.toyota.com", "autos-xchange.com", "autosxchange.com", "honda.com", "toyota.com", "subaru.com", "hyundaiusa.com", "kia.com", "nissanusa.com", "mazdausa.com", "chevrolet.com", "vw.com", "mitsubishicars.com", "jeep.com", "chrysler.com", "dodge.com", "ramtrucks.com", "mbusa.com", "lincoln.com", "porsche.com", "audi.com", "acura.com", "buick.com", "gmc.com", "cadillac.com", "infiniti.com", "genesis.com", "landroverusa.com", "miniusa.com", "volvocars.com"];
    return skip.some((domain) => host === domain || host.endsWith("." + domain));
  }

  function isRootUrl(value) {
    const url = safeUrl(value);
    if (!url) return true;
    try {
      const parsed = new URL(url);
      return (parsed.pathname === "/" || parsed.pathname === "") && !parsed.search;
    } catch (error) { return true; }
  }

  function showroomPageUrl(car) {
    if (!car) return null;
    const direct = safeUrl(car.dealer_url);
    if (direct && !isListingSiteUrl(direct)) return direct;
    const fallback = safeUrl(car.url);
    if (fallback && !isListingSiteUrl(fallback) && !isRootUrl(fallback)) return fallback;
    return null;
  }

  function carPageUrl(car) {
    if (!car) return null;
    const direct = safeUrl(car.showroom_car_url);
    if (direct && !isListingSiteUrl(direct)) return direct;
    const source = safeUrl(car.url);
    if (!source || isListingSiteUrl(source) || isRootUrl(source)) return null;
    const make = String(car.make || "").toLowerCase();
    const vin = String(car.vin || "").toLowerCase();
    if (make === "subaru") return source;
    if (vin && source.toLowerCase().includes(vin)) return source;
    return null;
  }

  function carSearchUrl(car) {
    if (!car) return null;
    const url = safeUrl(car.showroom_search_url);
    if (!url || isListingSiteUrl(url)) return null;
    return url;
  }

  function directionsUrl(car) {
    const address = carAddress(car);
    if (!address) return null;
    return "https://www.google.com/maps/dir/?api=1&destination=" + encodeURIComponent(address);
  }

  function locationText(car) {
    if (!car) return "";
    return [car.city, car.state].filter((part) => part !== null && part !== undefined && String(part).trim() !== "").join(", ");
  }

  function parseDate(value) {
    if (!value) return null;
    const text = String(value).trim();
    if (!text) return null;
    const dateOnly = text.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (dateOnly) return new Date(Number(dateOnly[1]), Number(dateOnly[2]) - 1, Number(dateOnly[3]));
    const dt = new Date(text);
    return Number.isNaN(dt.getTime()) ? null : dt;
  }

  function fmtDate(value) {
    if (value === null || value === undefined || value === "") return "Not listed";
    const dt = parseDate(value);
    if (!dt) return String(value);
    return new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric" }).format(dt);
  }

  function fmtTime(value) {
    const dt = parseDate(value);
    if (!dt) return "";
    return new Intl.DateTimeFormat("en-US", { hour: "numeric", minute: "2-digit" }).format(dt);
  }

  function fmtDateTime(value) {
    const dt = parseDate(value);
    if (!dt) return value ? String(value) : "Not listed";
    const now = new Date();
    const opts = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
    if (dt.getFullYear() !== now.getFullYear()) opts.year = "numeric";
    return new Intl.DateTimeFormat("en-US", opts).format(dt);
  }

  function cacheBusted(url) {
    return url + (url.indexOf("?") === -1 ? "?" : "&") + "t=" + Date.now();
  }

  function networkErrorText() {
    return STATIC_MODE
      ? "Could not reach the site data. Check your internet connection and try again."
      : "Could not reach the local server. Make sure it is running, then try again.";
  }

  function loadErrorText() {
    return STATIC_MODE
      ? "Could not load the car listings. Check your internet connection and try again."
      : "Could not load the car listings. Make sure the local server is running, then try again.";
  }

  function relativeTime(value) {
    const dt = parseDate(value);
    if (!dt) return "";
    const seconds = Math.round((Date.now() - dt.getTime()) / 1000);
    if (seconds < 45) return "just now";
    if (seconds < 3600) {
      const mins = Math.max(1, Math.round(seconds / 60));
      return mins + " min ago";
    }
    if (seconds < 86400) {
      const hours = Math.round(seconds / 3600);
      return hours + (hours === 1 ? " hr ago" : " hrs ago");
    }
    const days = Math.round(seconds / 86400);
    if (days < 14) return days + (days === 1 ? " day ago" : " days ago");
    return fmtDate(value);
  }

  function truncate(text, max) {
    const s = String(text || "");
    return s.length > max ? s.slice(0, max - 1).trimEnd() + "…" : s;
  }

  /* ------------------------------------------------------------------------
     Inline icons (no external assets)
     ------------------------------------------------------------------------ */

  const ICONS = {
    star: '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path class="star-path" d="M12 3.4l2.65 5.37 5.93.86-4.29 4.18 1.01 5.9L12 16.92l-5.3 2.79 1.01-5.9L3.42 9.63l5.93-.86L12 3.4z"/></svg>',
    chevron: '<svg class="chev" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>',
    store: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 10v9h16v-9"/><path d="M3 10l2-6h14l2 6"/><path d="M3 10a3 3 0 0 0 6 0 3 3 0 0 0 6 0 3 3 0 0 0 6 0"/><path d="M9 19v-5h6v5"/></svg>',
    external: '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 5h5v5"/><path d="M10 14L19 5"/><path d="M19 13v5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/></svg>',
    trash: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16"/><path d="M9 7V4h6v3"/><path d="M6 7l1 13h10l1-13"/><path d="M10 11v5M14 11v5"/></svg>',
    info: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 7.5v.01"/></svg>',
    search: '<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M16.5 16.5L21 21"/></svg>',
    alert: '<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l9.5 17h-19L12 3z"/><path d="M12 10v4"/><path d="M12 17.2v.01"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
    carFallback: '<svg viewBox="0 0 120 56" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 42h100"/><circle cx="30" cy="42" r="8"/><circle cx="90" cy="42" r="8"/><path d="M16 42l6-16c1.4-3.8 4.2-5.5 8.2-5.5h21c4 0 7.2 1.6 10 5.4l8.4 10.5 24.4 3.2c4.2.6 6.8 1.9 6.8 4.4H16z"/><path d="M44 21v11h22l-9-11z"/></svg>'
  };

  /* ------------------------------------------------------------------------
     Filtering, facets and browse rendering
     ------------------------------------------------------------------------ */

  function searchHaystack(car) {
    const key = car.key;
    if (state.searchIndex.has(key)) return state.searchIndex.get(key);
    const parts = [
      car.year, car.make, car.model, car.trim, car.vin, car.dealer_name, car.city, car.state, car.zip,
      car.body_type, car.fuel_type, car.transmission, car.drivetrain, car.exterior_color, car.interior_color,
      car.engine, carFeatures(car).join(" "), car.source_name, car.title_status, car.dealer_phone, car.address,
      car.description, conditionText(car.condition)
    ];
    const haystack = parts.filter((part) => part !== null && part !== undefined && part !== "").join(" ").toLowerCase();
    state.searchIndex.set(key, haystack);
    return haystack;
  }

  function compareMissingLast(a, b, getter, direction) {
    const av = getter(a);
    const bv = getter(b);
    const aOk = hasNumber(av);
    const bOk = hasNumber(bv);
    if (!aOk && !bOk) return 0;
    if (!aOk) return 1;
    if (!bOk) return -1;
    const an = Number(av);
    const bn = Number(bv);
    if (an === bn) return 0;
    return (an < bn ? -1 : 1) * direction;
  }

  function getFilteredCars(sortKey) {
    const f = state.filters;
    const tokens = String(f.q || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
    const yMin = hasNumber(f.yearMin) ? Number(f.yearMin) : null;
    const yMax = hasNumber(f.yearMax) ? Number(f.yearMax) : null;
    const pMin = hasNumber(f.priceMin) ? Number(f.priceMin) : null;
    const pMax = hasNumber(f.priceMax) ? Number(f.priceMax) : null;
    const mMin = hasNumber(f.mileageMin) ? Number(f.mileageMin) : null;
    const mMax = hasNumber(f.mileageMax) ? Number(f.mileageMax) : null;
    const maxDistance = hasNumber(f.maxDistance) ? Number(f.maxDistance) : 100;
    const selectedBrands = Array.isArray(f.brands) ? f.brands : [];
    const out = [];

    for (const car of state.cars) {
      if (!car || car.active === false) continue;
      if (tokens.length) {
        const haystack = searchHaystack(car);
        let ok = true;
        for (const token of tokens) {
          if (!haystack.includes(token)) { ok = false; break; }
        }
        if (!ok) continue;
      }
      if (f.make && car.make !== f.make) continue;
      if (f.model && car.model !== f.model) continue;
      if (selectedBrands.indexOf(car.make) === -1) continue;
      if (yMin !== null && (!hasNumber(car.year) || Number(car.year) < yMin)) continue;
      if (yMax !== null && (!hasNumber(car.year) || Number(car.year) > yMax)) continue;
      if (pMin !== null && (!hasNumber(car.price) || Number(car.price) < pMin)) continue;
      if (pMax !== null && (!hasNumber(car.price) || Number(car.price) > pMax)) continue;
      if (mMin !== null && (!hasNumber(car.mileage) || Number(car.mileage) < mMin)) continue;
      if (mMax !== null && (!hasNumber(car.mileage) || Number(car.mileage) > mMax)) continue;
      if (f.body && car.body_type !== f.body) continue;
      if (f.condition && car.condition !== f.condition) continue;
      if (f.fuel && car.fuel_type !== f.fuel) continue;
      if (f.drivetrain && (car.drivetrain || "") !== f.drivetrain) continue;
      if (f.dealer && (car.dealer_name || "") !== f.dealer) continue;
      if (hasNumber(car.distance_miles)) {
        if (Number(car.distance_miles) > maxDistance + 0.001) continue;
      } else if (maxDistance < 100) {
        continue;
      }
      out.push(car);
    }

    const specs = {
      price_asc: ["price", 1],
      price_desc: ["price", -1],
      mileage_asc: ["mileage", 1],
      year_desc: ["year", -1],
      distance_asc: ["distance_miles", 1]
    };
    const order = specs[sortKey] || specs.price_asc;
    const getters = {
      price: (car) => car.price,
      mileage: (car) => car.mileage,
      year: (car) => car.year,
      distance_miles: (car) => car.distance_miles
    };
    const primary = getters[order[0]];
    out.sort((a, b) => (
      compareMissingLast(a, b, primary, order[1]) ||
      compareMissingLast(a, b, (car) => car.price, 1) ||
      compareMissingLast(a, b, (car) => car.year, -1) ||
      carTitle(a).localeCompare(carTitle(b))
    ));
    return out;
  }

  function uniqueSorted(values) {
    const set = new Set();
    for (const value of values) {
      if (value !== null && value !== undefined && String(value).trim() !== "") set.add(String(value));
    }
    return Array.from(set).sort((a, b) => a.localeCompare(b, "en", { numeric: true, sensitivity: "base" }));
  }

  function setSelectOptions(select, values, placeholder, selected) {
    const list = uniqueSorted(values);
    const wanted = selected === null || selected === undefined ? "" : String(selected);
    select.innerHTML = '<option value="">' + esc(placeholder) + '</option>' +
      list.map((value) => '<option value="' + esc(value) + '">' + esc(value) + '</option>').join("");
    select.value = list.includes(wanted) ? wanted : "";
    return list;
  }

  function setCountedSelectOptions(select, values, placeholder, selected, order) {
    if (!select) return [];
    const counts = new Map();
    for (const value of values) {
      if (value === null || value === undefined || String(value).trim() === "") continue;
      const key = String(value);
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    const list = Array.from(counts.keys());
    if (Array.isArray(order) && order.length) {
      list.sort((a, b) => {
        const ia = order.indexOf(a);
        const ib = order.indexOf(b);
        if (ia !== -1 || ib !== -1) return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib);
        return a.localeCompare(b, "en", { numeric: true, sensitivity: "base" });
      });
    } else {
      list.sort((a, b) => a.localeCompare(b, "en", { numeric: true, sensitivity: "base" }));
    }
    const wanted = selected === null || selected === undefined ? "" : String(selected);
    select.innerHTML = '<option value="">' + esc(placeholder) + '</option>' +
      list.map((value) => '<option value="' + esc(value) + '">' + esc(value) + ' (' + fmtNumber(counts.get(value)) + ')</option>').join("");
    select.value = list.includes(wanted) ? wanted : "";
    return list;
  }

  function foldedFilterCount() {
    const f = state.filters;
    let n = 0;
    if (f.make) n += 1;
    if (f.model) n += 1;
    if (hasNumber(f.mileageMin) || hasNumber(f.mileageMax)) n += 1;
    if (f.dealer) n += 1;
    if (hasNumber(f.maxDistance) && Number(f.maxDistance) < 100) n += 1;
    return n;
  }

  function updateMoreFiltersLabel() {
    if (!refs.moreFiltersLabel) return;
    const n = foldedFilterCount();
    refs.moreFiltersLabel.textContent = n > 0 ? "More filters (" + n + ")" : "More filters";
  }

  function activeCars() {
    return state.cars.filter((car) => car && car.active !== false);
  }

  function populateModelOptions() {
    if (!refs.model) return;
    const make = state.filters.make;
    if (!make) {
      refs.model.innerHTML = '<option value="">Choose a make first</option>';
      refs.model.disabled = true;
      refs.model.value = "";
      state.filters.model = "";
      return;
    }
    const models = uniqueSorted(activeCars().filter((car) => car.make === make).map((car) => car.model));
    refs.model.disabled = false;
    const picked = setSelectOptions(refs.model, models, "All models", state.filters.model);
    state.filters.model = picked.includes(state.filters.model) ? state.filters.model : "";
  }

  function renderBrandOptions() {
    if (!refs.brandOptions) return;
    const counts = new Map();
    for (const car of activeCars()) {
      if (!car.make) continue;
      counts.set(car.make, (counts.get(car.make) || 0) + 1);
    }
    const selected = new Set(Array.isArray(state.filters.brands) ? state.filters.brands : []);
    const others = new Set();
    counts.forEach((count, make) => { if (DEFAULT_BRAND_LIST.indexOf(make) === -1) others.add(make); });
    selected.forEach((make) => { if (make && DEFAULT_BRAND_LIST.indexOf(make) === -1) others.add(make); });
    const otherList = Array.from(others).sort((a, b) => (counts.get(b) || 0) - (counts.get(a) || 0) || a.localeCompare(b));
    const optionHTML = (make) => {
      const n = counts.get(make) || 0;
      return '<label class="brand-option"><input type="checkbox" name="brand" value="' + esc(make) + '"' + (selected.has(make) ? ' checked' : '') + '>' +
        '<span class="brand-name">' + esc(make) + '</span><span class="brand-count" title="' + n + ' car' + (n === 1 ? '' : 's') + '">' + fmtNumber(n) + '</span></label>';
    };
    const popularHTML = DEFAULT_BRAND_LIST.map(optionHTML).join("");
    const otherHTML = otherList.length
      ? '<span class="brand-divider">Other brands</span>' + otherList.map(optionHTML).join("")
      : "";
    refs.brandOptions.innerHTML = popularHTML + otherHTML;
    updateBrandSummary();
  }

  function updateBrandSummary() {
    if (!refs.brandSummary) return;
    const selected = Array.isArray(state.filters.brands) ? state.filters.brands : [];
    const totalSet = new Set(activeCars().map((car) => car.make).filter(Boolean));
    if (refs.brandOptions) {
      refs.brandOptions.querySelectorAll('input[name="brand"]').forEach((box) => totalSet.add(box.value));
    }
    refs.brandSummary.textContent = selected.length + " of " + totalSet.size + " brands selected";
  }

  function syncBrandCheckboxes() {
    if (!refs.brandOptions) return;
    const selected = new Set(Array.isArray(state.filters.brands) ? state.filters.brands : []);
    refs.brandOptions.querySelectorAll('input[name="brand"]').forEach((box) => { box.checked = selected.has(box.value); });
    updateBrandSummary();
  }

  function buildFacets() {
    const cars = activeCars();
    const makes = setSelectOptions(refs.make, cars.map((car) => car.make), "All makes", state.filters.make);
    if (!makes.includes(state.filters.make)) {
      state.filters.make = "";
      state.filters.model = "";
    }
    populateModelOptions();

    const bodies = setSelectOptions(refs.body, cars.map((car) => car.body_type), "All body types", state.filters.body);
    state.filters.body = bodies.includes(state.filters.body) ? state.filters.body : "";
    const fuels = setSelectOptions(refs.fuel, cars.map((car) => car.fuel_type), "All fuel types", state.filters.fuel);
    state.filters.fuel = fuels.includes(state.filters.fuel) ? state.filters.fuel : "";
    const drivetrains = setCountedSelectOptions(
      refs.drivetrain, cars.map((car) => car.drivetrain), "All drivetrains", state.filters.drivetrain,
      ["AWD", "FWD", "4WD", "RWD", "2WD"]
    );
    state.filters.drivetrain = drivetrains.includes(state.filters.drivetrain) ? state.filters.drivetrain : "";
    const dealers = setSelectOptions(refs.dealer, cars.map((car) => car.dealer_name), "All showrooms", state.filters.dealer);
    state.filters.dealer = dealers.includes(state.filters.dealer) ? state.filters.dealer : "";

    const years = cars.map((car) => Number(car.year)).filter((year) => Number.isFinite(year) && year > 1900);
    if (refs.yearMin && refs.yearMax) {
      // Only model years 2024-2027 are kept; keep the filter bounds on that range.
      const minYear = 2024;
      const maxYear = 2027;
      refs.yearMin.min = String(minYear);
      refs.yearMin.max = String(maxYear);
      refs.yearMax.min = String(minYear);
      refs.yearMax.max = String(maxYear);
      refs.yearMin.placeholder = String(minYear);
      refs.yearMax.placeholder = String(maxYear);
    }
    void years;
    renderBrandOptions();
    syncControlsFromState();
  }

  function updateSearchClear() {
    if (refs.searchClear) refs.searchClear.hidden = !refs.searchInput.value;
  }

  function updateDistanceUI() {
    if (!refs.distance) return;
    const min = Number(refs.distance.min) || 5;
    const max = Number(refs.distance.max) || 100;
    let value = Number(state.filters.maxDistance);
    if (!Number.isFinite(value)) value = 100;
    value = Math.max(min, Math.min(max, value));
    refs.distance.value = String(value);
    const pct = ((value - min) / (max - min)) * 100;
    refs.distance.style.setProperty("--fill", Math.max(0, Math.min(100, pct)) + "%");
    refs.distanceOut.textContent = value + " mi";
  }

  function syncControlsFromState() {
    const f = state.filters;
    refs.searchInput.value = f.q || "";
    updateSearchClear();

    refs.make.value = f.make || "";
    if (refs.make.value !== (f.make || "")) {
      refs.make.value = "";
      f.make = "";
      f.model = "";
    }
    populateModelOptions();

    refs.body.value = f.body || "";
    if (refs.body.value !== (f.body || "")) { refs.body.value = ""; f.body = ""; }
    refs.fuel.value = f.fuel || "";
    if (refs.fuel.value !== (f.fuel || "")) { refs.fuel.value = ""; f.fuel = ""; }
    if (refs.drivetrain) {
      refs.drivetrain.value = f.drivetrain || "";
      if (refs.drivetrain.value !== (f.drivetrain || "")) { refs.drivetrain.value = ""; f.drivetrain = ""; }
    }
    refs.dealer.value = f.dealer || "";
    if (refs.dealer.value !== (f.dealer || "")) { refs.dealer.value = ""; f.dealer = ""; }

    refs.yearMin.value = f.yearMin === null || f.yearMin === undefined ? "" : f.yearMin;
    refs.yearMax.value = f.yearMax === null || f.yearMax === undefined ? "" : f.yearMax;
    refs.priceMin.value = f.priceMin === null || f.priceMin === undefined ? "" : f.priceMin;
    refs.priceMax.value = f.priceMax === null || f.priceMax === undefined ? "" : f.priceMax;
    refs.mileageMin.value = f.mileageMin === null || f.mileageMin === undefined ? "" : f.mileageMin;
    refs.mileageMax.value = f.mileageMax === null || f.mileageMax === undefined ? "" : f.mileageMax;

    const radios = refs.filtersForm.querySelectorAll('input[name="condition"]');
    radios.forEach((radio) => { radio.checked = radio.value === (f.condition || ""); });

    refs.sortSelect.value = state.sort;
    updateDistanceUI();
    syncBrandCheckboxes();
    updateMoreFiltersLabel();
    updateChips();
    updateMobileFilterCount();
  }

  function getActiveChips() {
    const f = state.filters;
    const chips = [];
    const q = String(f.q || "").trim();
    if (q) chips.push({ key: "q", keys: ["q"], label: "Search: \u201c" + truncate(q, 26) + "\u201d" });
    if (f.make) chips.push({ key: "make", keys: ["make", "model"], label: f.make });
    if (f.model) chips.push({ key: "model", keys: ["model"], label: f.model });
    if (!isDefaultBrandSelection(f.brands)) {
      const selectedCount = Array.isArray(f.brands) ? f.brands.length : 0;
      chips.push({ key: "brands", keys: ["brands"], label: "Brands: " + selectedCount + " selected" });
    }

    const yearChanged = (hasNumber(f.yearMin) && Number(f.yearMin) !== 2024) || (hasNumber(f.yearMax) && Number(f.yearMax) !== 2027);
    if (yearChanged) {
      chips.push({
        key: "year", keys: ["yearMin", "yearMax"],
        label: "Year " + (hasNumber(f.yearMin) ? String(Math.round(Number(f.yearMin))) : "any") + "\u2013" + (hasNumber(f.yearMax) ? String(Math.round(Number(f.yearMax))) : "any")
      });
    }
    if (hasNumber(f.priceMin) || hasNumber(f.priceMax)) {
      chips.push({
        key: "price", keys: ["priceMin", "priceMax"],
        label: "Price " + (hasNumber(f.priceMin) ? fmtPrice(f.priceMin) : "any") + "\u2013" + (hasNumber(f.priceMax) ? fmtPrice(f.priceMax) : "any")
      });
    }
    if (hasNumber(f.mileageMin) || hasNumber(f.mileageMax)) {
      chips.push({
        key: "mileage", keys: ["mileageMin", "mileageMax"],
        label: "Mileage " + (hasNumber(f.mileageMin) ? fmtMiles(f.mileageMin) : "any") + "\u2013" + (hasNumber(f.mileageMax) ? fmtMiles(f.mileageMax) : "any")
      });
    }
    if (f.condition) chips.push({ key: "condition", keys: ["condition"], label: "Condition: " + conditionText(f.condition) });
    if (f.body) chips.push({ key: "body", keys: ["body"], label: "Body: " + f.body });
    if (f.fuel) chips.push({ key: "fuel", keys: ["fuel"], label: "Fuel: " + f.fuel });
    if (f.drivetrain) chips.push({ key: "drivetrain", keys: ["drivetrain"], label: "Drivetrain: " + f.drivetrain });
    if (f.dealer) chips.push({ key: "dealer", keys: ["dealer"], label: "Showroom: " + f.dealer });
    if (hasNumber(f.maxDistance) && Number(f.maxDistance) < 100) {
      chips.push({ key: "maxDistance", keys: ["maxDistance"], label: "Within " + Math.round(Number(f.maxDistance)) + " mi" });
    }
    return chips;
  }

  function updateChips() {
    if (!refs.activeChips) return;
    const chips = getActiveChips();
    if (!chips.length) {
      refs.activeChips.innerHTML = "";
      return;
    }
    const closeIcon = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
    refs.activeChips.innerHTML = chips.map((chip) => (
      '<span class="filter-chip"><span class="filter-chip-label">' + esc(chip.label) + '</span>' +
      '<button type="button" data-action="remove-filter" data-keys="' + esc(chip.keys.join(",")) + '" aria-label="Remove filter ' + esc(chip.label) + '">' + closeIcon + '</button></span>'
    )).join("") + '<button type="button" class="chip-clear-all" data-action="reset-filters">Clear all</button>';
  }

  function updateMobileFilterCount() {
    if (!refs.filterCountBadge) return;
    const count = getActiveChips().filter((chip) => chip.key !== "q").length;
    updateMoreFiltersLabel();
    refs.filterCountBadge.textContent = String(count);
    refs.filterCountBadge.hidden = count === 0;
    if (refs.filtersApply) refs.filtersApply.textContent = count > 0 ? "Show results (" + count + " filter" + (count === 1 ? "" : "s") + ")" : "Show results";
  }

  function cancelScheduledFilterRender() {
    if (filterRenderTimer) {
      clearTimeout(filterRenderTimer);
      filterRenderTimer = null;
    }
  }

  function scheduleFilterRender(delay) {
    cancelScheduledFilterRender();
    filterRenderTimer = setTimeout(() => {
      filterRenderTimer = null;
      renderBrowse();
    }, typeof delay === "number" ? delay : 180);
  }

  function applyFiltersNow() {
    cancelScheduledFilterRender();
    updateChips();
    updateMobileFilterCount();
    renderBrowse();
  }

  function onFormInput(event) {
    const target = event.target;
    if (!target || !target.id) return;
    if (target.id === "filter-distance") {
      state.filters.maxDistance = Number(target.value);
      state.page = 1;
      updateDistanceUI();
      updateChips();
      updateMobileFilterCount();
      scheduleFilterRender(40);
      return;
    }
    const key = NUMBER_INPUT_KEYS[target.id];
    if (key) {
      state.filters[key] = target.value;
      state.page = 1;
      updateChips();
      updateMobileFilterCount();
      scheduleFilterRender(220);
    }
  }

  function onFormChange(event) {
    const target = event.target;
    if (!target) return;
    if (target.name === "brand" && target.type === "checkbox") {
      const current = new Set(Array.isArray(state.filters.brands) ? state.filters.brands : []);
      if (target.checked) current.add(target.value); else current.delete(target.value);
      state.filters.brands = Array.from(current);
      if (!target.checked && state.filters.make === target.value) {
        state.filters.make = "";
        state.filters.model = "";
        populateModelOptions();
      }
      state.page = 1;
      updateBrandSummary();
      applyFiltersNow();
      return;
    }
    if (target.id === "filter-make") {
      const makeValue = target.value || "";
      if (makeValue && !(state.filters.brands || []).includes(makeValue)) {
        state.filters.brands = (state.filters.brands || []).concat([makeValue]);
        syncBrandCheckboxes();
      }
      state.filters.make = makeValue;
      state.filters.model = "";
      state.page = 1;
      populateModelOptions();
      applyFiltersNow();
      return;
    }
    const key = SELECT_KEYS[target.id];
    if (key) {
      state.filters[key] = target.value || "";
      state.page = 1;
      applyFiltersNow();
      return;
    }
    if (target.name === "condition" && target.type === "radio") {
      state.filters.condition = target.value || "";
      state.page = 1;
      applyFiltersNow();
      return;
    }
    if (target.id === "filter-distance") {
      state.filters.maxDistance = Number(target.value);
      state.page = 1;
      updateDistanceUI();
      applyFiltersNow();
      return;
    }
    const numberKey = NUMBER_INPUT_KEYS[target.id];
    if (numberKey) {
      state.filters[numberKey] = target.value;
      state.page = 1;
      applyFiltersNow();
    }
  }

  function removeFilterKeys(keys) {
    const set = new Set(keys);
    let changed = false;
    set.forEach((key) => {
      if (key === "q") {
        if (state.filters.q !== "") changed = true;
        state.filters.q = "";
      } else if (key === "maxDistance") {
        if (Number(state.filters.maxDistance) !== 100) changed = true;
        state.filters.maxDistance = 100;
      } else if (key === "brands") {
        if (!isDefaultBrandSelection(state.filters.brands)) changed = true;
        state.filters.brands = DEFAULT_BRAND_LIST.slice();
        if (state.filters.make && state.filters.brands.indexOf(state.filters.make) === -1) {
          state.filters.make = "";
          state.filters.model = "";
        }
      } else if (key === "make") {
        if (state.filters.make !== "" || state.filters.model !== "") changed = true;
        state.filters.make = "";
        state.filters.model = "";
      } else if (Object.prototype.hasOwnProperty.call(DEFAULT_FILTERS, key)) {
        if (state.filters[key] !== DEFAULT_FILTERS[key]) changed = true;
        state.filters[key] = DEFAULT_FILTERS[key];
      }
    });
    if (!changed) return;
    cancelScheduledFilterRender();
    state.page = 1;
    syncControlsFromState();
    renderBrowse();
  }

  function resetFilters() {
    cancelScheduledFilterRender();
    state.filters = freshDefaultFilters();
    state.page = 1;
    syncControlsFromState();
    renderBrowse();
  }

  /* ------------------------------------------------------------------------
     Loading, empty and pagination states
     ------------------------------------------------------------------------ */

  function skeletonHTML(count) {
    const n = count || 6;
    const cards = [];
    for (let i = 0; i < n; i += 1) {
      cards.push(
        '<div class="skeleton-card"><div class="sk-media"></div><div class="sk-body">' +
        '<div class="sk-row"><div class="sk-line big" style="width:55%"></div><div class="sk-line" style="width:20%"></div></div>' +
        '<div class="sk-line w-40"></div><div class="sk-line w-80"></div><div class="sk-row"><div class="sk-line w-40"></div><div class="sk-line w-40"></div></div>' +
        '</div></div>'
      );
    }
    return '<div class="skeleton-grid" aria-hidden="true">' + cards.join("") + '</div>';
  }

  function emptyStateHTML(options) {
    return '<div class="empty-state"><div class="empty-icon" aria-hidden="true">' + (options.icon || ICONS.search) + '</div>' +
      '<h3>' + esc(options.title || "Nothing here yet") + '</h3>' +
      '<p>' + esc(options.text || "") + '</p>' +
      (options.actions ? '<div class="empty-actions">' + options.actions + '</div>' : "") + '</div>';
  }

  function getPageList(current, total) {
    if (total <= 7) {
      const all = [];
      for (let i = 1; i <= total; i += 1) all.push(i);
      return all;
    }
    const wanted = new Set([1, total, current, current - 1, current + 1]);
    if (current <= 3) { wanted.add(2); wanted.add(3); wanted.add(4); }
    if (current >= total - 2) { wanted.add(total - 1); wanted.add(total - 2); wanted.add(total - 3); }
    const sorted = Array.from(wanted).filter((n) => n >= 1 && n <= total).sort((a, b) => a - b);
    const out = [];
    let previous = 0;
    for (const n of sorted) {
      if (previous && n - previous > 1) out.push("…");
      out.push(n);
      previous = n;
    }
    return out;
  }

  function renderPagination(totalPages) {
    if (!refs.pagination) return;
    if (totalPages <= 1) {
      refs.pagination.hidden = true;
      refs.pagination.innerHTML = "";
      return;
    }
    const current = state.page;
    const pages = getPageList(current, totalPages).map((page) => {
      if (page === "…") return '<span class="page-ellipsis" aria-hidden="true">…</span>';
      return '<button type="button" class="page-btn" data-action="page" data-page="' + page + '"' +
        (page === current ? ' aria-current="page"' : "") + ' aria-label="Page ' + page + '">' + page + '</button>';
    }).join("");
    refs.pagination.hidden = false;
    refs.pagination.innerHTML =
      '<button type="button" class="page-btn" data-action="page" data-page="' + (current - 1) + '"' + (current <= 1 ? " disabled" : "") + ' aria-label="Previous page">← Prev</button>' +
      pages +
      '<button type="button" class="page-btn" data-action="page" data-page="' + (current + 1) + '"' + (current >= totalPages ? " disabled" : "") + ' aria-label="Next page">Next →</button>';
  }

  function scrollToResults() {
    if (!refs.resultsTop) return;
    refs.resultsTop.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
  }

  function emptyBrowseHTML() {
    if (state.error && !state.cars.length) {
      return emptyStateHTML({
        icon: ICONS.alert,
        title: "Couldn't load the listings",
        text: state.error,
        actions: '<button type="button" class="btn btn-primary" data-action="retry-load">Try again</button>'
      });
    }
    if (getActiveChips().length > 0 || state.cars.length > 0) {
      return emptyStateHTML({
        icon: ICONS.search,
        title: "No cars match these filters",
        text: "Try widening the distance, clearing the search, or removing a filter. The listings themselves are still loaded.",
        actions: '<button type="button" class="btn btn-primary" data-action="reset-filters">Reset all filters</button>'
      });
    }
    if (!state.meta || !state.meta.last_updated) {
      return emptyStateHTML({
        icon: ICONS.refresh,
        title: "No listings yet",
        text: "The local database is empty. Run a refresh to pull live cars from the public data sources. It can take a minute or two.",
        actions: '<button type="button" class="btn btn-primary" data-action="trigger-refresh">Refresh listings</button>'
      });
    }
    return emptyStateHTML({
      icon: ICONS.carFallback,
      title: "No cars in range right now",
      text: "The last refresh did not return any cars inside 100 miles of 94588. Try refreshing again in a little while.",
      actions: '<button type="button" class="btn btn-primary" data-action="trigger-refresh">Refresh listings</button>'
    });
  }

  function renderBrowse() {
    if (!refs.browseContent) return;
    const isBest = state.view === "best";
    refs.viewKicker.textContent = isBest ? "Best price" : "Browse all new cars";
    refs.viewTitle.textContent = isBest ? "Cheapest new cars first" : "New cars near 94588";
    refs.viewDesc.textContent = isBest
      ? "The lowest new-car asking prices under your filters, ranked from cheapest to most expensive."
      : "Every new car from named showrooms inside 100 miles, with duplicate cars merged to the lowest price.";
    refs.sortWrap.hidden = isBest;
    refs.fixedSort.hidden = !isBest;
    refs.bestNote.hidden = !isBest;
    updateChips();
    updateMobileFilterCount();

    if (state.loading && !state.cars.length) {
      refs.resultsCount.textContent = "Loading cars…";
      refs.resultsFootnote.textContent = "";
      refs.browseContent.innerHTML = skeletonHTML(isBest ? 5 : 6);
      refs.pagination.hidden = true;
      return;
    }

    const chips = getActiveChips();
    const filtered = getFilteredCars(isBest ? "price_asc" : state.sort);
    const total = filtered.length;
    const pageSize = isBest ? PAGE_SIZE_BEST : PAGE_SIZE_ALL;
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    if (state.page > totalPages) state.page = totalPages;
    if (state.page < 1) state.page = 1;
    const start = (state.page - 1) * pageSize;
    const end = Math.min(start + pageSize, total);

    if (!total) {
      refs.resultsCount.textContent = state.error && !state.cars.length ? "Listings unavailable" : "0 cars match";
      refs.resultsFootnote.textContent = state.cars.length && chips.length ? "Filtered from " + fmtNumber(state.cars.length) + " total" : "";
      refs.browseContent.innerHTML = emptyBrowseHTML();
      refs.pagination.hidden = true;
      return;
    }

    refs.resultsCount.textContent = "Showing " + fmtNumber(start + 1) + "–" + fmtNumber(end) + " of " + fmtNumber(total) + " car" + (total === 1 ? "" : "s");
    const defaultBrandsOn = isDefaultBrandSelection(state.filters.brands);
    if (chips.length) {
      refs.resultsFootnote.textContent = "Filtered from " + fmtNumber(state.cars.length) + " total" + (defaultBrandsOn ? " · default 11-brand filter on" : "");
    } else if (isBest) {
      refs.resultsFootnote.textContent = "One card per car · lowest asking price shown" + (defaultBrandsOn ? " · default 11-brand filter on" : "");
    } else {
      refs.resultsFootnote.textContent = defaultBrandsOn ? "Default 11-brand filter on" : "";
    }

    const pageCars = filtered.slice(start, end);
    if (isBest) {
      refs.browseContent.innerHTML = '<div class="rank-list">' + pageCars.map((car, index) => bestRowHTML(car, start + index + 1)).join("") + '</div>';
    } else {
      refs.browseContent.innerHTML = '<div class="car-grid">' + pageCars.map((car) => carCardHTML(car)).join("") + '</div>';
    }
    renderPagination(totalPages);
  }

  /* ------------------------------------------------------------------------
     Card, ranked-row and watchlist HTML builders
     ------------------------------------------------------------------------ */

  function watchButtonHTML(key, title, className) {
    const watching = state.watchKeys.has(key);
    const label = watching ? "Watching" : "Watch";
    const aria = (watching ? "Remove " : "Add ") + (title || "this car") + (watching ? " from your watchlist" : " to your watchlist");
    return '<button type="button" class="' + esc(className) + (watching ? " is-watching" : "") + '" data-action="toggle-watch" data-key="' + esc(key) +
      '" data-watch-title="' + esc(title || "this car") + '" aria-pressed="' + (watching ? "true" : "false") + '" aria-label="' + esc(aria) + '">' +
      '<span class="watch-star">' + ICONS.star + '</span><span class="watch-text">' + label + '</span></button>';
  }

  function priceMoveInfo(car) {
    const change = car.price_change;
    if (change && (change.direction === "up" || change.direction === "down")) {
      let amount = hasNumber(change.amount) ? Math.abs(Number(change.amount)) : 0;
      if (!amount && hasNumber(car.price) && hasNumber(change.previous_price)) amount = Math.abs(Number(car.price) - Number(change.previous_price));
      if (amount > 0) {
        return {
          direction: change.direction,
          amount: amount,
          note: "since last check",
          title: "Price went " + change.direction + " " + fmtPrice(amount) + " since the previous recorded refresh" + (change.changed_at ? " (" + fmtDateTime(change.changed_at) + ")" : "") + "."
        };
      }
    }
    if (hasNumber(car.previous_price) && hasNumber(car.price) && Number(car.previous_price) !== Number(car.price)) {
      const direction = Number(car.previous_price) > Number(car.price) ? "down" : "up";
      const amount = Math.abs(Number(car.previous_price) - Number(car.price));
      return {
        direction: direction,
        amount: amount,
        note: car.price_change_source ? "source-reported" : "vs prior price",
        title: "The listing source reports a previous asking price of " + fmtPrice(car.previous_price) + ", compared with " + fmtPrice(car.price) + " now."
      };
    }
    return null;
  }

  function priceMovesHTML(car) {
    const move = priceMoveInfo(car);
    if (!move) return "";
    const arrow = move.direction === "down" ? "↓" : "↑";
    return '<div class="price-moves"><span class="move-badge move-' + move.direction + '" title="' + esc(move.title) + '">' +
      arrow + " " + esc(fmtPrice(move.amount)) + ' <small>' + esc(move.note) + '</small></span></div>';
  }

  function mediaHTML(car, options) {
    const opts = options || {};
    const photos = carPhotos(car);
    const photo = photos[0] || null;
    const loading = opts.eager ? 'loading="eager"' : 'loading="lazy"';
    const fallback = '<div class="car-fallback">' + ICONS.carFallback + '<span>Photo not available</span></div>';
    if (!photo) return fallback;
    const controls = opts.controls && photos.length > 1
      ? '<button type="button" class="photo-nav photo-prev" data-action="photo-step" data-step="-1" aria-label="Previous photo">‹</button>' +
        '<button type="button" class="photo-nav photo-next" data-action="photo-step" data-step="1" aria-label="Next photo">›</button>' +
        '<span class="photo-count" data-photo-count>1 / ' + photos.length + '</span>'
      : "";
    return fallback + '<img class="car-img" data-gallery-img src="' + esc(photo) + '" alt="' + esc(carTitle(car) + " photo") + '" ' + loading +
      ' decoding="async" referrerpolicy="no-referrer">' + controls;
  }

  function updateGallery(galleryEl, index) {
    if (!galleryEl) return;
    const car = findCarByKey(galleryEl.dataset.key);
    const photos = carPhotos(car);
    if (!photos.length) return;
    const next = ((index % photos.length) + photos.length) % photos.length;
    galleryEl.dataset.index = String(next);
    const img = galleryEl.querySelector("[data-gallery-img]");
    if (img) {
      img.classList.remove("is-error");
      img.src = photos[next];
    }
    const count = galleryEl.querySelector("[data-photo-count]");
    if (count) count.textContent = (next + 1) + " / " + photos.length;
    const scope = galleryEl.closest(".modal") || galleryEl.parentElement;
    if (scope) {
      scope.querySelectorAll("[data-photo-thumb]").forEach((el) => {
        el.classList.toggle("is-active", Number(el.dataset.index) === next);
      });
    }
  }

  function conditionBadgeHTML(car) {
    // Every card in this app passed the new-only filter, including source
    // listings that omit the condition field.
    return '<span class="badge cond-new">New</span>';
  }

  function matchBadgeHTML(car) {
    const count = Number(car.offer_count);
    if (!(count > 1)) return "";
    return '<span class="badge badge-match" title="The lowest price is shown here. Other showrooms are listed under this car.">' +
      count + ' showrooms · lowest</span>';
  }

  function dealerActionsHTML(car, compact) {
    const digits = phoneDigits(car.dealer_phone);
    const site = showroomPageUrl(car);
    const maps = directionsUrl(car);
    const cls = "btn btn-ghost btn-sm dealer-action";
    const missing = "btn btn-ghost btn-sm dealer-action is-missing";
    const name = dealerLabel(car);
    const out = [];
    out.push(digits
      ? '<a class="' + cls + '" href="tel:' + esc(digits) + '" aria-label="Call showroom ' + esc(name) + '">Call showroom</a>'
      : '<button type="button" class="' + missing + '" disabled title="Phone not listed">Call showroom</button>');
    out.push(site
      ? '<a class="' + cls + '" href="' + esc(site) + '" target="_blank" rel="noopener noreferrer" aria-label="Open the website for ' + esc(name) + ' in a new tab">Showroom website ' + ICONS.external + '</a>'
      : '<button type="button" class="' + missing + '" disabled title="Showroom website not listed">Showroom website</button>');
    out.push(maps
      ? '<a class="' + cls + '" href="' + esc(maps) + '" target="_blank" rel="noopener noreferrer" aria-label="Open directions to ' + esc(name) + ' in maps">Directions ' + ICONS.external + '</a>'
      : '<button type="button" class="' + missing + '" disabled title="Showroom address not listed">Directions</button>');
    return '<div class="dealer-actions' + (compact ? ' dealer-actions-compact' : '') + '">' + out.join("") + '</div>';
  }

  function dealerLineHTML(car, compact) {
    const address = carAddress(car);
    const digits = phoneDigits(car.dealer_phone);
    const phoneHTML = car.dealer_phone
      ? (digits ? '<a href="tel:' + esc(digits) + '">' + esc(car.dealer_phone) + '</a>' : esc(car.dealer_phone))
      : "";
    let html = '<div class="dealer-line">' + ICONS.store + '<div class="dealer-line-text"><span class="dealer-name">' + esc(dealerLabel(car)) + '</span>';
    if (address) html += '<span class="dealer-address"> · ' + esc(address) + '</span>';
    const contact = [];
    if (phoneHTML) contact.push('<span class="dealer-phone">Phone: ' + phoneHTML + '</span>');
    if (!phoneHTML) contact.push('<span class="is-missing">Phone not listed</span>');
    if (!address) contact.push('<span class="is-missing">Address not listed</span>');
    if (contact.length) html += '<span class="dealer-contact">' + contact.join("") + '</span>';
    html += dealerActionsHTML(car, Boolean(compact));
    return html + '</div></div>';
  }

  function featuresBlockHTML(car, options) {
    const opts = options || {};
    const features = carFeatures(car);
    if (!features.length) {
      return '<div class="features-block"><span class="features-title">Features</span><span class="features-empty">Not listed by source</span></div>';
    }
    const items = features.map((feature) => '<li>' + esc(feature) + '</li>').join("");
    if (opts.collapsible) {
      return '<details class="features-block card-features"><summary><span class="features-title">Features</span> <span class="features-count">(' + features.length + ')</span>' +
        ICONS.chevron + '</summary><ul class="feature-list">' + items + '</ul></details>';
    }
    return '<section class="detail-section span-2 features-section"><h3>Features (' + features.length + ')</h3><ul class="feature-list feature-list-full">' + items + '</ul></section>';
  }

  function otherOffersHTML(car) {
    const offers = Array.isArray(car.other_offers) ? car.other_offers.filter((offer) => offer && hasNumber(offer.price)) : [];
    if (!offers.length) return "";
    const items = offers.map((offer) => {
      const loc = [offer.city, offer.state].filter(Boolean).join(", ");
      const dist = hasNumber(offer.distance_miles) ? fmtDistance(offer.distance_miles) + " away" : "";
      const metaBits = [loc, dist, offer.source_name].filter(Boolean).join(" · ");
      const url = safeUrl(offer.showroom_car_url);
      const diff = hasNumber(car.price) && hasNumber(offer.price) ? Number(offer.price) - Number(car.price) : null;
      let diffLabel = "";
      if (diff !== null) diffLabel = diff > 0 ? "+" + fmtPrice(diff) + " more" : diff === 0 ? "Same price" : fmtPrice(Math.abs(diff)) + " less";
      return '<li class="other-offer"><div class="other-offer-main"><span class="other-offer-dealer">' +
        esc(offer.dealer_name || (offer.seller_type === "private" ? "Private seller" : "Showroom not listed")) + '</span>' +
        '<span class="other-offer-meta">' + esc(metaBits) +
        (url ? ' · <a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Car page ↗</a>' : "") + '</span></div>' +
        '<span class="other-offer-price">' + esc(fmtPrice(offer.price)) + (diffLabel ? '<small>' + esc(diffLabel) + '</small>' : "") + '</span></li>';
    }).join("");
    const count = offers.length;
    return '<details class="other-offers"><summary><span>Also at these showrooms (' + count + ')</span>' + ICONS.chevron +
      '</summary><ul class="other-list">' + items + '</ul></details>';
  }

  function carCardHTML(car) {
    const key = car.key || "";
    const keyAttr = esc(key);
    const title = carTitle(car);
    const carPage = carPageUrl(car);
    const carSearch = carSearchUrl(car);
    const offers = otherOffersHTML(car);
    const specs = [
      { label: "Mileage", value: hasNumber(car.mileage) ? fmtMiles(car.mileage) : "Not listed", missing: !hasNumber(car.mileage) },
      { label: "Drivetrain", value: car.drivetrain || "Not listed", missing: !car.drivetrain },
      { label: "Fuel", value: car.fuel_type || "Not listed", missing: !car.fuel_type },
      { label: "Engine", value: car.engine || "Not listed", missing: !car.engine },
      { label: "Exterior", value: car.exterior_color || "Not listed", missing: !car.exterior_color },
      { label: "Interior", value: car.interior_color || "Not listed", missing: !car.interior_color },
      { label: "Transmission", value: car.transmission || "Not listed", missing: !car.transmission },
      { label: "Distance", value: hasNumber(car.distance_miles) ? fmtDistance(car.distance_miles) : "Not listed", missing: !hasNumber(car.distance_miles) }
    ];
    const specsHTML = specs.map((spec) => (
      '<div class="spec"><dt class="spec-label">' + esc(spec.label) + '</dt><dd class="spec-value' + (spec.missing ? " is-missing" : "") + '" title="' + esc(spec.value) + '">' + esc(spec.value) + '</dd></div>'
    )).join("");

    return '<article class="car-card" data-key="' + keyAttr + '">' +
      '<div class="car-media" data-gallery="card" data-key="' + keyAttr + '" data-index="0">' + mediaHTML(car, { controls: true }) +
        '<div class="media-badges">' + conditionBadgeHTML(car) + matchBadgeHTML(car) + '</div>' +
        watchButtonHTML(key, title, "watch-pill") +
      '</div>' +
      '<div class="car-body">' +
        '<div class="car-heading"><div class="car-title-wrap"><h3 class="car-title">' + esc(title) + '</h3>' +
          (car.trim ? '<p class="car-trim">' + esc(car.trim) + '</p>' : "") + '</div>' +
          '<div class="price-wrap"><div class="car-price">' + esc(fmtPrice(car.price)) + '</div>' + priceMovesHTML(car) + '</div>' +
        '</div>' +
        '<dl class="spec-row">' + specsHTML + '</dl>' +
        featuresBlockHTML(car, { collapsible: true }) +
        dealerLineHTML(car) +
        offers +
        '<div class="card-actions">' +
          '<button type="button" class="btn btn-primary btn-sm card-details-btn" data-action="view-details" data-key="' + keyAttr + '" aria-label="View full details for ' + esc(title) + '">View details</button>' +
          (carPage
            ? '<a class="btn btn-ghost btn-sm" href="' + esc(carPage) + '" target="_blank" rel="noopener noreferrer" aria-label="Open this exact ' + esc(title) + ' on the showroom website in a new tab">View car on showroom site ' + ICONS.external + '</a>'
            : (carSearch
              ? '<a class="btn btn-ghost btn-sm" href="' + esc(carSearch) + '" target="_blank" rel="noopener noreferrer" aria-label="Search this VIN on the showroom website in a new tab">Search this VIN on showroom site ' + ICONS.external + '</a>'
              : '<button type="button" class="btn btn-ghost btn-sm is-missing" disabled title="No exact car page or showroom search link found">No direct car page</button>')) +
        '</div>' +
      '</div></article>';
  }

  function bestRowHTML(car, rank) {
    const key = car.key || "";
    const keyAttr = esc(key);
    const title = carTitle(car);
    const carPage = carPageUrl(car);
    const carSearch = carSearchUrl(car);
    const rankText = String(rank).padStart(2, "0");
    const rankClass = rank === 1 ? " rank-1 top-rank" : (rank <= 3 ? " top-rank rank-" + rank : "");
    const chips = [];
    chips.push('<span class="info-chip">' + esc(hasNumber(car.mileage) ? fmtMiles(car.mileage) : "Mileage not listed") + '</span>');
    chips.push('<span class="info-chip">' + esc(hasNumber(car.distance_miles) ? fmtDistance(car.distance_miles) + " away" : "Distance not listed") + '</span>');
    if (car.fuel_type) chips.push('<span class="info-chip">' + esc(car.fuel_type) + '</span>');
    if (car.drivetrain) chips.push('<span class="info-chip">' + esc(car.drivetrain) + '</span>');
    if (car.engine) chips.push('<span class="info-chip">' + esc(car.engine) + '</span>');
    if (car.exterior_color) chips.push('<span class="info-chip">' + esc(car.exterior_color) + '</span>');
    if (Number(car.offer_count) > 1) chips.push('<span class="info-chip chip-match">Lowest of ' + Number(car.offer_count) + ' showrooms</span>');

    return '<article class="rank-row' + rankClass + '" data-key="' + keyAttr + '">' +
      '<div class="rank-num" aria-label="Rank ' + rank + '">' + rankText + '</div>' +
      '<div class="rank-media">' + mediaHTML(car) + '<div class="media-badges">' + conditionBadgeHTML(car) + '</div></div>' +
      '<div class="rank-info">' +
        '<div class="rank-title-line"><h3 class="rank-title">' + esc(title) + '</h3>' + (rank === 1 ? '<span class="best-flag">Best price</span>' : "") + '</div>' +
        (car.trim ? '<p class="rank-trim">' + esc(car.trim) + '</p>' : "") +
        '<div class="rank-chips">' + chips.join("") + '</div>' +
        dealerLineHTML(car, true) +
        otherOffersHTML(car) +
      '</div>' +
      '<div class="rank-side">' +
        '<div class="rank-price-wrap"><div class="rank-price">' + esc(fmtPrice(car.price)) + '</div>' + priceMovesHTML(car) + '</div>' +
        '<div class="rank-actions">' + watchButtonHTML(key, title, "btn btn-ghost btn-sm watch-row-btn") +
          (carPage ? '<a class="btn btn-ghost btn-sm" href="' + esc(carPage) + '" target="_blank" rel="noopener noreferrer" aria-label="Open this exact ' + esc(title) + ' on the showroom website in a new tab">View car ' + ICONS.external + '</a>' : (carSearch ? '<a class="btn btn-ghost btn-sm" href="' + esc(carSearch) + '" target="_blank" rel="noopener noreferrer" aria-label="Search this VIN on the showroom website in a new tab">Search VIN ' + ICONS.external + '</a>' : "")) +
          '<button type="button" class="btn btn-primary btn-sm" data-action="view-details" data-key="' + keyAttr + '" aria-label="View full details for ' + esc(title) + '">Details</button></div>' +
      '</div></article>';
  }

  /* ------------------------------------------------------------------------
     Watchlist view
     ------------------------------------------------------------------------ */

  function sparklineHTML(history) {
    const points = (Array.isArray(history) ? history : [])
      .filter((point) => point && hasNumber(point.price))
      .map((point) => {
        const dt = parseDate(point.observed_at);
        return { t: dt ? dt.getTime() : 0, p: Number(point.price) };
      })
      .sort((a, b) => a.t - b.t);

    if (!points.length) {
      return '<div class="sparkline-wrap"><div class="sparkline-caption"><span>No price history yet</span><span>Next refresh starts it</span></div></div>';
    }

    const W = 220;
    const H = 62;
    const padX = 9;
    const padY = 10;
    const prices = points.map((point) => point.p);
    const min = Math.min.apply(null, prices);
    const max = Math.max.apply(null, prices);
    const span = max - min;
    const xAt = (index) => points.length === 1 ? W / 2 : padX + (index * (W - padX * 2)) / (points.length - 1);
    const yAt = (price) => span === 0 ? H / 2 : H - padY - ((price - min) / span) * (H - padY * 2);
    const coords = points.map((point, index) => [xAt(index), yAt(point.p)]);
    const linePoints = coords.map((pair) => pair[0].toFixed(1) + "," + pair[1].toFixed(1)).join(" ");
    const areaPoints = coords.length > 1
      ? coords[0][0].toFixed(1) + "," + (H - 3) + " " + linePoints + " " + coords[coords.length - 1][0].toFixed(1) + "," + (H - 3)
      : "";
    const last = coords[coords.length - 1];
    const aria = "Price history with " + points.length + " snapshot" + (points.length === 1 ? "" : "s") +
      ", from " + fmtPrice(prices[0]) + " to " + fmtPrice(prices[prices.length - 1]) + ".";
    const line = points.length > 1
      ? '<polyline class="spark-line" points="' + linePoints + '"/>'
      : '<line class="spark-line" x1="' + padX + '" y1="' + (H / 2).toFixed(1) + '" x2="' + (W - padX) + '" y2="' + (H / 2).toFixed(1) + '" stroke-dasharray="4 5"/>';

    return '<div class="sparkline-wrap">' +
      '<svg class="sparkline" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(aria) + '">' +
        (areaPoints ? '<polygon class="spark-area" points="' + areaPoints + '"/>' : "") +
        '<line x1="' + padX + '" y1="' + (H - 3) + '" x2="' + (W - padX) + '" y2="' + (H - 3) + '" stroke="rgba(18,32,42,0.08)" stroke-width="1"/>' +
        line +
        '<circle class="spark-dot" cx="' + last[0].toFixed(1) + '" cy="' + last[1].toFixed(1) + '" r="4.2"/>' +
      '</svg>' +
      '<div class="sparkline-caption"><span>Price history</span><span>Latest ' + esc(fmtPrice(prices[prices.length - 1])) + '</span></div>' +
    '</div>';
  }

  function historyHTML(history) {
    const list = (Array.isArray(history) ? history : [])
      .filter((point) => point && hasNumber(point.price))
      .slice()
      .sort((a, b) => {
        const da = parseDate(a.observed_at);
        const db = parseDate(b.observed_at);
        return (db ? db.getTime() : 0) - (da ? da.getTime() : 0);
      });
    if (!list.length) {
      return '<p class="history-empty">No price snapshots yet. Your first snapshot is saved on the next refresh.</p>';
    }
    const rows = list.map((point) => {
      const sourceLabel = point.dealer_name || sourceDisplayName(point.source) || "Listing";
      const isPrior = point.basis === "source_previous";
      return '<li class="history-row"><span class="history-row-date" title="' + esc(fmtDateTime(point.observed_at)) + '">' + esc(fmtDate(point.observed_at)) + '</span>' +
        '<span class="history-row-mid">' + esc(sourceLabel) + (isPrior ? '<span class="basis-tag">Source prior price</span>' : "") + '</span>' +
        '<span class="history-row-price">' + esc(fmtPrice(point.price)) + '</span></li>';
    }).join("");
    const extra = list.length === 1 ? '<p class="history-empty">History grows with each refresh.</p>' : "";
    return '<div class="history-box"><div class="history-title">Saved snapshots</div><ul class="history-list">' + rows + '</ul>' + extra + '</div>';
  }

  function deltaPillHTML(change, pct) {
    if (!hasNumber(change)) return '<span class="delta-pill delta-flat">No change data yet</span>';
    const n = Number(change);
    if (Math.abs(n) < 0.5) return '<span class="delta-pill delta-flat">No change since added</span>';
    let pctText = "";
    if (hasNumber(pct)) {
      const p = Math.abs(Number(pct));
      if (p >= 0.05) pctText = " (" + p.toFixed(1) + "%)";
    }
    if (n < 0) return '<span class="delta-pill delta-down">↓ ' + esc(fmtPrice(Math.abs(n))) + ' since added' + esc(pctText) + '</span>';
    return '<span class="delta-pill delta-up">↑ ' + esc(fmtPrice(n)) + ' since added' + esc(pctText) + '</span>';
  }

  function lastChangeHTML(item) {
    const change = item.last_change;
    if (change && (change.direction === "up" || change.direction === "down")) {
      const amount = hasNumber(change.amount) ? Math.abs(Number(change.amount)) : null;
      const move = (change.direction === "down" ? "↓ " : "↑ ") + (amount !== null ? fmtPrice(amount) : "Price changed");
      return "Last move: <strong>" + esc(move) + "</strong>" + (change.changed_at ? " on " + esc(fmtDateTime(change.changed_at)) : "") +
        (hasNumber(change.previous_price) ? " (was " + esc(fmtPrice(change.previous_price)) + ")" : "") + ".";
    }
    return "No price change recorded since you started watching this car.";
  }

  function watchCardHTML(item) {
    if (!item) return "";
    const car = item.car;
    const key = item.key || (car && car.key) || "";
    const keyAttr = esc(key);

    if (!car) {
      return '<article class="watch-card watch-missing" data-key="' + keyAttr + '"><div class="watch-info">' +
        '<div class="watch-top"><div><h3 class="watch-title">Saved car</h3><p class="watch-sub">The listing details for this entry are not available.</p></div>' +
        '<button type="button" class="icon-btn watch-remove" data-action="remove-watch" data-key="' + keyAttr + '" aria-label="Remove from watchlist" title="Remove from watchlist">' + ICONS.trash + '</button></div>' +
        '<div class="watch-actions"><button type="button" class="btn btn-ghost btn-sm" data-action="remove-watch" data-key="' + keyAttr + '">Remove from watchlist</button></div>' +
        '</div></article>';
    }

    const active = car.active !== false;
    const title = carTitle(car);
    const carPage = carPageUrl(car);
    const carSearch = carSearchUrl(car);
    const current = hasNumber(item.current_price) ? Number(item.current_price) : (hasNumber(car.price) ? Number(car.price) : null);
    const added = hasNumber(item.added_price) ? Number(item.added_price) : null;
    let change = hasNumber(item.change_since_added) ? Number(item.change_since_added) : null;
    if (change === null && current !== null && added !== null) change = current - added;
    let pct = hasNumber(item.change_pct_since_added) ? Number(item.change_pct_since_added) : null;
    if (pct === null && added && change !== null) pct = (change / added) * 100;
    const subParts = [car.trim, car.condition ? conditionText(car.condition) : null, dealerLabel(car), locationText(car)].filter(Boolean);
    const history = Array.isArray(item.history) ? item.history : [];

    return '<article class="watch-card" data-key="' + keyAttr + '">' +
      '<div class="watch-media">' + mediaHTML(car) + '<div class="media-badges">' + conditionBadgeHTML(car) +
        (!active ? '<span class="badge badge-inactive">Not in latest pull</span>' : "") + '</div></div>' +
      '<div class="watch-info">' +
        '<div class="watch-top"><div><h3 class="watch-title">' + esc(title) + '</h3><p class="watch-sub">' + esc(subParts.join(" · ")) + '</p></div>' +
          '<button type="button" class="icon-btn watch-remove" data-action="remove-watch" data-key="' + keyAttr + '" aria-label="Remove ' + esc(title) + ' from watchlist" title="Remove from watchlist">' + ICONS.trash + '</button></div>' +
        (!active ? '<div class="watch-inactive-note">' + ICONS.info + '<span>This car is not in the latest listing pull. It may have sold, or its source may be temporarily missing. Its last known details and your price history are still here.</span></div>' : "") +
        '<div class="watch-price-row">' +
          '<div class="watch-price-now"><span class="mini-label">Now</span><strong>' + esc(current !== null ? fmtPrice(current) : "Not listed") + '</strong></div>' +
          '<div class="watch-price-added"><span class="mini-label">When added</span><span>' + esc(added !== null ? fmtPrice(added) : "Not listed") + '</span></div>' +
          '<div class="watch-delta">' + deltaPillHTML(change, pct) + '</div>' +
        '</div>' +
        '<p class="watch-last-change">' + lastChangeHTML(item) + '</p>' +
        '<div class="watch-history">' + sparklineHTML(history) + historyHTML(history) + '</div>' +
        dealerLineHTML(car, true) +
        '<div class="watch-actions">' +
          '<button type="button" class="btn btn-primary btn-sm" data-action="view-details" data-key="' + keyAttr + '">View details</button>' +
          (carPage ? '<a class="btn btn-ghost btn-sm" href="' + esc(carPage) + '" target="_blank" rel="noopener noreferrer">View car on showroom site ' + ICONS.external + '</a>' : (carSearch ? '<a class="btn btn-ghost btn-sm" href="' + esc(carSearch) + '" target="_blank" rel="noopener noreferrer">Search this VIN on showroom site ' + ICONS.external + '</a>' : "")) +
        '</div>' +
      '</div></article>';
  }

  function watchSkeletonHTML() {
    let html = "";
    for (let i = 0; i < 2; i += 1) {
      html += '<div class="skeleton-card"><div class="sk-media" style="aspect-ratio:16/5"></div><div class="sk-body">' +
        '<div class="sk-row"><div class="sk-line big" style="width:46%"></div><div class="sk-line" style="width:22%"></div></div>' +
        '<div class="sk-line w-80"></div><div class="sk-line w-60"></div><div class="sk-line w-40"></div></div></div>';
    }
    return html;
  }

  function renderWatchView() {
    if (!refs.watchList) return;
    if ((state.loading || state.watchLoading) && !state.watchLoaded && !state.watchItems.length) {
      refs.watchList.innerHTML = watchSkeletonHTML();
      return;
    }
    if (state.watchError && !state.watchLoaded && !state.watchItems.length) {
      refs.watchList.innerHTML = emptyStateHTML({
        icon: ICONS.alert,
        title: "Couldn't load your watchlist",
        text: state.watchError,
        actions: '<button type="button" class="btn btn-primary" data-action="retry-watchlist">Try again</button>'
      });
      return;
    }
    if (!state.watchItems.length) {
      refs.watchList.innerHTML = emptyStateHTML({
        icon: ICONS.star,
        title: "Your watchlist is empty",
        text: "Tap Watch on any car to save it here. Each refresh saves a new price snapshot, so you can see if a car went down or up over time.",
        actions: '<button type="button" class="btn btn-primary" data-action="go-view" data-view="all">Browse new cars</button>' +
          '<button type="button" class="btn btn-ghost" data-action="go-view" data-view="best">See best prices</button>'
      });
      return;
    }
    const warning = state.watchError
      ? '<div class="watch-inactive-note">' + ICONS.info + '<span>' + esc(state.watchError) + ' Showing the last watchlist loaded in this browser.</span></div>'
      : "";
    const localNote = STATIC_MODE
      ? '<div class="watch-inactive-note">' + ICONS.info + '<span>On the hosted site, your watchlist is saved in this browser. It does not sync between your phone and laptop.</span></div>'
      : "";
    refs.watchList.innerHTML = warning + localNote + state.watchItems.map((item) => watchCardHTML(item)).join("");
  }

  /* ------------------------------------------------------------------------
     Car details modal
     ------------------------------------------------------------------------ */

  function textRow(label, value) {
    const missing = value === null || value === undefined || String(value).trim() === "";
    return '<div class="detail-row"><dt>' + esc(label) + '</dt><dd' + (missing ? ' class="is-missing"' : "") + '>' + (missing ? "Not listed" : esc(value)) + '</dd></div>';
  }

  function htmlRow(label, html, present) {
    return '<div class="detail-row"><dt>' + esc(label) + '</dt><dd' + (present ? "" : ' class="is-missing"') + '>' + (present ? html : "Not listed") + '</dd></div>';
  }

  function findCarByKey(key) {
    if (!key) return null;
    const direct = state.cars.find((car) => car && car.key === key);
    if (direct) return direct;
    const item = state.watchItems.find((entry) => entry && entry.key === key);
    return item && item.car ? item.car : null;
  }

  function modalOfferHTML(offer, primaryPrice, isBest) {
    const dealer = offer.dealer_name || (offer.seller_type === "private" ? "Private seller" : "Showroom not listed");
    const meta = [];
    const loc = [offer.city, offer.state, offer.zip].filter(Boolean).join(" ");
    if (loc) meta.push(esc(loc));
    if (hasNumber(offer.distance_miles)) meta.push(esc(fmtDistance(offer.distance_miles) + " away"));
    const digits = phoneDigits(offer.dealer_phone);
    if (offer.dealer_phone) {
      meta.push(digits ? '<a href="tel:' + esc(digits) + '">' + esc(offer.dealer_phone) + '</a>' : esc(offer.dealer_phone));
    }
    const url = safeUrl(offer.showroom_car_url);
    const searchUrl = carSearchUrl(offer);
    if (url) meta.push('<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Car page ↗</a>');
    else if (searchUrl) meta.push('<a href="' + esc(searchUrl) + '" target="_blank" rel="noopener noreferrer">Search this VIN ↗</a>');
    const diff = !isBest && hasNumber(primaryPrice) && hasNumber(offer.price) ? Number(offer.price) - Number(primaryPrice) : null;
    const diffLabel = diff === null ? "" : diff > 0 ? "+" + fmtPrice(diff) + " more" : diff === 0 ? "Same price" : fmtPrice(Math.abs(diff)) + " less";
    return '<li class="modal-offer' + (isBest ? " is-best" : "") + '"><div><span class="modal-offer-dealer">' + esc(dealer) + '</span>' +
      (meta.length ? '<span class="modal-offer-meta">' + meta.join(" · ") + '</span>' : "") + '</div>' +
      '<span class="modal-offer-price">' + esc(fmtPrice(offer.price)) + (diffLabel ? '<small>' + esc(diffLabel) + '</small>' : "") + '</span></li>';
  }

  function renderModal(car, key) {
    const keyAttr = esc(key);
    const title = carTitle(car);
    const active = car.active !== false;
    const site = showroomPageUrl(car);
    const carPage = carPageUrl(car);
    const carSearch = carSearchUrl(car);
    const maps = directionsUrl(car);
    const photos = carPhotos(car);
    const phone = car.dealer_phone || null;
    const digits = phoneDigits(phone);
    const subtitleParts = [car.trim, dealerLabel(car) !== "Not listed" ? dealerLabel(car) : null, locationText(car) || null].filter(Boolean);
    const badges = conditionBadgeHTML(car) + matchBadgeHTML(car) + (!active ? '<span class="badge badge-inactive">Not in the latest pull</span>' : "");
    const kicker = (car.source_name || sourceDisplayName(car.source) || "Listing") + " · " + (active ? "Current listing" : "Last known details");

    const carRows = [
      textRow("Year", hasNumber(car.year) ? String(Math.round(Number(car.year))) : null),
      textRow("Make", car.make || null),
      textRow("Model", car.model || null),
      textRow("Trim", car.trim || null),
      textRow("Body type", car.body_type || null),
      htmlRow("Mileage", esc(fmtMiles(car.mileage)), hasNumber(car.mileage)),
      htmlRow("Condition", "New", true),
      textRow("Exterior color", car.exterior_color || null),
      textRow("Interior color", car.interior_color || null),
      htmlRow("VIN", car.vin ? '<span class="mono">' + esc(car.vin) + '</span> <button type="button" class="copy-btn" data-action="copy-vin" data-vin="' + esc(car.vin) + '">Copy</button>' : "", Boolean(car.vin))
    ].join("");

    const powerRows = [
      textRow("Engine", car.engine || null),
      textRow("Fuel type", car.fuel_type || null),
      textRow("Transmission", car.transmission || null),
      textRow("Drivetrain", car.drivetrain || null)
    ].join("");

    const priceChange = car.price_change;
    let appChangeHTML = "None recorded yet";
    if (priceChange && (priceChange.direction === "up" || priceChange.direction === "down")) {
      let amount = hasNumber(priceChange.amount) ? Math.abs(Number(priceChange.amount)) : 0;
      if (!amount && hasNumber(car.price) && hasNumber(priceChange.previous_price)) amount = Math.abs(Number(car.price) - Number(priceChange.previous_price));
      const arrow = priceChange.direction === "down" ? "↓ Down" : "↑ Up";
      appChangeHTML = arrow + " " + esc(fmtPrice(amount)) + (priceChange.changed_at ? " on " + esc(fmtDateTime(priceChange.changed_at)) : "") +
        (hasNumber(priceChange.previous_price) ? " (was " + esc(fmtPrice(priceChange.previous_price)) + ")" : "");
    }

    let priorPriceHTML = "";
    if (hasNumber(car.previous_price)) {
      const relation = hasNumber(car.price) ? (Number(car.previous_price) > Number(car.price) ? "higher than now" : Number(car.previous_price) < Number(car.price) ? "lower than now" : "same as now") : "";
      priorPriceHTML = esc(fmtPrice(car.previous_price)) + (relation ? ' <span class="muted-inline">(' + esc(relation) + ')</span>' : "");
    }

    const priceRows = [
      htmlRow("Asking price", esc(fmtPrice(car.price)), hasNumber(car.price)),
      htmlRow("Price change tracked here", appChangeHTML, true),
      htmlRow("Dealer's previous price", priorPriceHTML, hasNumber(car.previous_price)),
      htmlRow("Market value (source)", esc(fmtPrice(car.market_value)), hasNumber(car.market_value)),
      textRow("Deal label (source)", car.deal_label || null),
      textRow("Price note", car.price_note || null)
    ].join("");

    const sellerType = car.seller_type === "dealer" ? "Dealer" : null;
    const phoneHTML = phone ? (digits ? '<a href="tel:' + esc(digits) + '">' + esc(phone) + '</a>' : esc(phone)) : "";
    const showroomLinkHTML = site
      ? '<a href="' + esc(site) + '" target="_blank" rel="noopener noreferrer">' + esc(site) + '</a>'
      : "";
    const carPageLinkHTML = carPage
      ? '<a href="' + esc(carPage) + '" target="_blank" rel="noopener noreferrer">' + esc(carPage) + '</a>'
      : "";
    const carSearchLinkHTML = carSearch
      ? '<a href="' + esc(carSearch) + '" target="_blank" rel="noopener noreferrer">' + esc(carSearch) + '</a>'
      : "";
    const directionsLinkHTML = maps
      ? '<a href="' + esc(maps) + '" target="_blank" rel="noopener noreferrer">Open directions in maps ↗</a>'
      : "";
    const buyRows = [
      textRow("Showroom", dealerLabel(car) !== "Showroom not listed" ? dealerLabel(car) : null),
      textRow("Seller type", sellerType),
      textRow("Street address", car.address || null),
      textRow("Full showroom address", carAddress(car) || null),
      textRow("City", car.city || null),
      textRow("State", car.state || null),
      textRow("ZIP code", car.zip || null),
      htmlRow("Distance from 94588", esc(fmtDistance(car.distance_miles)), hasNumber(car.distance_miles)),
      htmlRow("Showroom phone", phoneHTML, Boolean(phone)),
      htmlRow("Showroom website", showroomLinkHTML, Boolean(site)),
      htmlRow("Directions", directionsLinkHTML, Boolean(maps)),
      htmlRow("Exact car page on showroom site", carPageLinkHTML, Boolean(carPage)),
      htmlRow("Showroom inventory search for this VIN", carSearchLinkHTML, Boolean(carSearch))
    ].join("");

    const sourceList = Array.isArray(car.sources) ? car.sources.filter(Boolean) : [];
    const otherSources = sourceList.length > 1 ? sourceList.map((id) => sourceDisplayName(id)).join(", ") : null;
    const dateRows = [
      htmlRow("Exact car page on showroom site", carPageLinkHTML, Boolean(carPage)),
      htmlRow("Date listed (source)", esc(fmtDate(car.date_listed)), Boolean(car.date_listed)),
      htmlRow("First seen by app", esc(fmtDateTime(car.first_seen_at)), Boolean(car.first_seen_at)),
      htmlRow("Last seen", esc(fmtDateTime(car.last_seen)), Boolean(car.last_seen)),
      textRow("Listing source", car.source_name || sourceDisplayName(car.source) || null),
      textRow("Also listed on", otherSources),
      textRow("Title status", car.title_status || null)
    ].join("");

    const others = Array.isArray(car.other_offers) ? car.other_offers.filter((offer) => offer && hasNumber(offer.price)) : [];
    const primaryOffer = {
      dealer_name: car.dealer_name, seller_type: car.seller_type, city: car.city, state: car.state, zip: car.zip,
      distance_miles: car.distance_miles, price: car.price, dealer_phone: car.dealer_phone, url: car.url,
      showroom_car_url: car.showroom_car_url,
      showroom_search_url: car.showroom_search_url
    };
    const offerRows = modalOfferHTML(primaryOffer, car.price, true) + others.map((offer) => modalOfferHTML(offer, car.price, false)).join("");
    const showroomLabel = 1 + others.length;

    const notices = [];
    if (!active) notices.push('<div class="modal-notice">' + ICONS.info + '<span>This car is not in the latest listing pull. These are its last known details. It may have sold or the source may be temporarily missing.</span></div>');
    if (car.price_note) notices.push('<div class="modal-notice">' + ICONS.info + '<span>Price note from the source: ' + esc(car.price_note) + '</span></div>');

    const photoStrip = photos.length > 1
      ? '<div class="modal-photo-strip" aria-label="Car photos">' + photos.map((photo, index) =>
          '<button type="button" class="modal-thumb' + (index === 0 ? " is-active" : "") + '" data-action="photo-pick" data-index="' + index +
          '" data-photo-thumb aria-label="Show photo ' + (index + 1) + ' of ' + photos.length + '"><img src="' + esc(photo) +
          '" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></button>'
        ).join("") + '</div>'
      : "";

    refs.modalContent.innerHTML =
      '<div class="modal-hero" data-gallery="modal" data-key="' + keyAttr + '" data-index="0">' + mediaHTML(car, { eager: true, controls: true }) +
        '<div class="modal-hero-badges">' + badges + '</div></div>' +
      '<div class="modal-body">' +
        photoStrip +
        '<div class="modal-heading"><div><span class="modal-kicker">' + esc(kicker) + '</span><h2 id="modalTitle">' + esc(title) + '</h2>' +
          (subtitleParts.length ? '<p class="modal-sub">' + esc(subtitleParts.join(" · ")) + '</p>' : "") + '</div>' +
          '<div class="modal-price-wrap"><span class="modal-price">' + esc(fmtPrice(car.price)) + '</span>' + priceMovesHTML(car) + '</div></div>' +
        '<div class="modal-actions">' + watchButtonHTML(key, title, "btn btn-lime modal-watch-btn") +
          (digits ? '<a class="btn btn-primary" href="tel:' + esc(digits) + '" aria-label="Call showroom ' + esc(dealerLabel(car)) + '">Call showroom</a>' : '<button type="button" class="btn btn-ghost is-missing" disabled title="Phone not listed">Call showroom</button>') +
          (site ? '<a class="btn btn-ghost" href="' + esc(site) + '" target="_blank" rel="noopener noreferrer">Showroom website ' + ICONS.external + '</a>' : '<button type="button" class="btn btn-ghost is-missing" disabled title="Showroom website not listed">Showroom website</button>') +
          (maps ? '<a class="btn btn-ghost" href="' + esc(maps) + '" target="_blank" rel="noopener noreferrer">Directions ' + ICONS.external + '</a>' : '<button type="button" class="btn btn-ghost is-missing" disabled title="Address not listed">Directions</button>') +
          (carPage ? '<a class="btn btn-ghost" href="' + esc(carPage) + '" target="_blank" rel="noopener noreferrer">View car on showroom site ' + ICONS.external + '</a>' : (carSearch ? '<a class="btn btn-ghost" href="' + esc(carSearch) + '" target="_blank" rel="noopener noreferrer">Search this VIN on showroom site ' + ICONS.external + '</a>' : '<button type="button" class="btn btn-ghost is-missing" disabled title="No exact car page or showroom search link found">No direct car page</button>')) +
        '</div>' +
        notices.join("") +
        '<div class="modal-grid">' +
          '<div class="modal-col">' +
            '<section class="detail-section"><h3>The car</h3><dl class="detail-list">' + carRows + '</dl></section>' +
            '<section class="detail-section"><h3>Under the hood</h3><dl class="detail-list">' + powerRows + '</dl></section>' +
          '</div>' +
          '<div class="modal-col">' +
            '<section class="detail-section"><h3>Price intel</h3><dl class="detail-list">' + priceRows + '</dl></section>' +
            '<section class="detail-section"><h3>Where to buy</h3><dl class="detail-list">' + buyRows + '</dl></section>' +
            '<section class="detail-section"><h3>Listing &amp; dates</h3><dl class="detail-list">' + dateRows + '</dl></section>' +
          '</div>' +
          featuresBlockHTML(car, { collapsible: false }) +
        '</div>' +
        '<section class="modal-offers"><h3>' + (showroomLabel > 1 ? "Showrooms for this car (" + showroomLabel + ") — lowest price first" : "Showroom for this car") + '</h3>' +
          '<ul class="modal-offer-list">' + offerRows + '</ul>' +
          (showroomLabel === 1 ? '<p class="modal-footnote">No other showrooms were found for this car in the current pull.</p>' : "") +
        '</section>' +
        '<p class="modal-footnote">Distances are straight-line miles from ZIP 94588. Asking prices are before taxes, title, and dealer fees. Photos, features, and other details come from the listing source. Add this car to your watchlist to save its price history on each refresh.</p>' +
      '</div>';
  }

  function openModal(key) {
    const car = findCarByKey(key);
    if (!car) {
      showToast("Car details are not available right now.", "error", 3200);
      return;
    }
    if (state.modalCloseTimer) {
      clearTimeout(state.modalCloseTimer);
      state.modalCloseTimer = null;
    }
    if (!state.modalKey) state.lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    state.modalKey = key;
    renderModal(car, key);
    refs.modalOverlay.hidden = false;
    document.body.classList.add("modal-open");
    window.requestAnimationFrame(() => {
      refs.modalOverlay.classList.add("is-open");
      if (refs.modalClose) refs.modalClose.focus({ preventScroll: true });
    });
  }

  function closeModal() {
    if (!state.modalKey && refs.modalOverlay.hidden) return;
    state.modalKey = null;
    refs.modalOverlay.classList.remove("is-open");
    document.body.classList.remove("modal-open");
    if (state.modalCloseTimer) clearTimeout(state.modalCloseTimer);
    state.modalCloseTimer = setTimeout(() => {
      if (!state.modalKey) refs.modalOverlay.hidden = true;
      state.modalCloseTimer = null;
    }, 190);
    const focusTarget = state.lastFocused;
    state.lastFocused = null;
    if (focusTarget && document.contains(focusTarget)) {
      try { focusTarget.focus({ preventScroll: true }); } catch (error) { /* ignore */ }
    }
  }

  /* ------------------------------------------------------------------------
     Hero stats, data sources view, freshness and refresh polling
     ------------------------------------------------------------------------ */

  function updateStats() {
    const meta = state.meta || {};
    const cars = activeCars();
    const carCount = hasNumber(meta.car_count) ? Number(meta.car_count) : cars.length;
    const dealerCount = hasNumber(meta.dealer_count) ? Number(meta.dealer_count) : uniqueSorted(cars.map((car) => car.dealer_name)).length;
    const matchCount = hasNumber(meta.multi_offer_count) ? Number(meta.multi_offer_count) : cars.filter((car) => Number(car.offer_count) > 1).length;
    refs.statCars.textContent = state.loading && !state.cars.length ? "—" : fmtNumber(carCount);
    refs.statDealers.textContent = state.loading && !state.cars.length ? "—" : fmtNumber(dealerCount);
    refs.statMatches.textContent = state.loading && !state.cars.length ? "—" : fmtNumber(matchCount);
    const prices = cars.map((car) => car.price).filter((price) => hasNumber(price)).map(Number);
    refs.statCheapest.textContent = prices.length ? fmtPrice(Math.min.apply(null, prices)) : "—";
  }

  function sourceStatusKey(source) {
    const raw = String(source && source.status ? source.status : "").toLowerCase();
    if (raw === "live" || raw === "included" || raw === "ok") return "live";
    if (raw === "blocked" || raw === "error") return "blocked";
    if (raw === "not_used" || raw === "unused" || raw === "skipped") return "not-used";
    return source && source.used ? "live" : "not-used";
  }

  function sourceStatusLabel(source, key) {
    if (source && source.status_label) return source.status_label;
    if (key === "live") return "Included";
    if (key === "blocked") return "Blocked";
    return "Not used";
  }

  function runStatusInfo(source) {
    const raw = String(source && source.status ? source.status : "").toLowerCase();
    const labels = { ok: "OK", partial: "Partial", error: "Error", rate_limited: "Limit reached", skipped: "Skipped" };
    const safeKey = Object.prototype.hasOwnProperty.call(labels, raw) ? raw : "";
    return { key: safeKey, label: labels[raw] || (raw ? titleCase(raw) : "Info") };
  }

  function renderSourcesView() {
    if (!refs.sourcesContent) return;
    const meta = state.meta;
    if (!meta) {
      if (state.loading) {
        refs.sourcesContent.innerHTML = '<div class="source-grid" aria-hidden="true">' +
          [1, 2, 3, 4].map(() => '<div class="source-card"><div class="sk-line w-40"></div><div class="sk-line"></div><div class="sk-line w-80"></div><div class="sk-line w-60"></div></div>').join("") +
          '</div>';
        return;
      }
      refs.sourcesContent.innerHTML = emptyStateHTML({
        icon: ICONS.alert,
        title: "Source information is not available",
        text: state.error || (STATIC_MODE ? "The page could not load its data. Check your internet connection and try again." : "The page could not load its data. Try again once the local server is running."),
        actions: '<button type="button" class="btn btn-primary" data-action="retry-load">Try again</button>'
      });
      return;
    }

    const sources = Array.isArray(meta.sources) ? meta.sources : [];
    const liveCount = sources.filter((source) => source && sourceStatusKey(source) === "live").length;
    const checkedAt = meta.last_checked || meta.last_updated;
    const updatedText = checkedAt ? "Last checked " + fmtDateTime(checkedAt) + ". " : "";
    const introText = updatedText + "Distances are straight-line miles from ZIP 94588. " +
      (sources.length ? liveCount + " of " + sources.length + " checked source" + (sources.length === 1 ? " is" : "s are") + " included in the current pull." : "Source details will appear after the first refresh.");

    const cards = sources.map((source, index) => {
      const statusKey = sourceStatusKey(source);
      const statusLabel = sourceStatusLabel(source, statusKey);
      const url = safeUrl(source.url);
      const footBits = [];
      if (statusKey === "live" && hasNumber(source.listing_count)) {
        const count = Number(source.listing_count);
        footBits.push(fmtNumber(count) + " listing" + (count === 1 ? "" : "s") + " in the current pull");
      } else if (statusKey === "blocked") {
        footBits.push("Left out of the current pull");
      } else {
        footBits.push("Not included in the current pull");
      }
      if (source.last_success_at) footBits.push("Last checked " + relativeTime(source.last_success_at));
      return '<article class="source-card source-' + esc(statusKey) + '">' +
        '<div class="source-head"><div class="source-name-wrap"><span class="source-index">' + String(index + 1).padStart(2, "0") + '</span><h3>' + esc(source.name || sourceDisplayName(source.id)) + '</h3></div>' +
        '<span class="status-pill status-' + esc(statusKey) + '">' + esc(statusLabel) + '</span></div>' +
        (source.coverage ? '<p class="source-coverage">' + esc(source.coverage) + '</p>' : "") +
        (source.note ? '<p class="source-note">' + esc(source.note) + '</p>' : "") +
        '<div class="source-foot"><span class="source-count">' + esc(footBits.join(" · ")) + '</span>' +
        (url ? '<a class="source-link" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Open source ↗</a>' : "") + '</div></article>';
    }).join("");

    const refreshSources = meta.refresh && Array.isArray(meta.refresh.sources) ? meta.refresh.sources : [];
    let refreshNotes = "";
    if (refreshSources.length) {
      const rows = refreshSources.map((source) => {
        const info = runStatusInfo(source);
        const countText = hasNumber(source.listings) ? ' <span class="source-count">(' + fmtNumber(source.listings) + ' listings)</span>' : "";
        return '<li class="refresh-note"><span class="run-pill run-' + esc(info.key) + '">' + esc(info.label) + '</span><span><strong>' +
          esc(source.name || sourceDisplayName(source.id) || "Source") + ':</strong> ' + esc(source.message || "Checked.") + countText + '</span></li>';
      }).join("");
      refreshNotes = '<section class="refresh-notes" aria-label="Last refresh notes"><h3>Last refresh by source</h3><ul class="refresh-notes-list">' + rows + '</ul></section>';
    }

    const explain = [
      { num: "01", title: "100 miles from 94588", text: "Every new car from a showroom is checked against the center of ZIP 94588 in Pleasanton. Distance is straight-line miles, and only cars inside the radius are kept." },
      { num: "02", title: "One car, one card", text: "Same-car matching uses the VIN first. If a VIN is missing, it falls back to year + make + model + trim with near mileage, so the same car is not counted twice." },
      { num: "03", title: "Lowest price wins", text: "When one car is listed at several showrooms, the cheapest asking price is the card you see. The other showrooms and their prices sit underneath it." },
      { num: "04", title: "Price history, saved honestly", text: "Each refresh stores a new price snapshot. Your watchlist compares the current price with when you added it and shows real drops or increases. Nothing is backfilled or invented." }
    ].map((item) => '<article class="explain-card"><span class="explain-num">' + item.num + '</span><h3>' + esc(item.title) + '</h3><p>' + esc(item.text) + '</p></article>').join("");

    refs.sourcesContent.innerHTML =
      '<section class="sources-hero"><div><h3>Real listings. Clear limits.</h3><p>' + esc(introText) + '</p></div>' +
        '<div class="sources-hero-stat"><strong>' + (hasNumber(meta.car_count) ? esc(fmtNumber(meta.car_count)) : "—") + '</strong><span>cars in the current pull</span></div></section>' +
      (srcsCardWrap(cards, sources.length)) +
      refreshNotes +
      '<div class="explain-grid" aria-label="How the data works">' + explain + '</div>' +
      '<div class="access-note">' + ICONS.info + '<p><strong>No logins, CAPTCHAs, or paywalls were bypassed.</strong> 94588 Cars only used public listing pages and public data feeds. If a site blocked automated access or required a key, it is listed above and left out. Prices are advertised asking prices before taxes, title, and dealer fees, and a car can sell between refreshes.</p></div>';
  }

  function srcsCardWrap(cards, count) {
    if (!count) {
      return '<div class="empty-state"><div class="empty-icon" aria-hidden="true">' + ICONS.info + '</div><h3>No source details yet</h3><p>Source information will appear here after the first refresh.</p></div>';
    }
    return '<div class="source-grid">' + cards + '</div>';
  }

  function updateFreshnessUI() {
    const meta = state.meta;
    const refresh = meta && meta.refresh ? meta.refresh : null;
    const running = Boolean((refresh && refresh.running) || state.refreshStarting);
    refs.refreshBtn.disabled = running;
    refs.refreshBtn.classList.toggle("is-busy", running);
    refs.refreshBtn.setAttribute("aria-busy", running ? "true" : "false");
    refs.refreshLabel.textContent = running ? "Refreshing…" : "Refresh";

    if (running) {
      if (STATIC_MODE) {
        refs.updatedMain.textContent = "Checking for new data…";
        refs.updatedSub.textContent = "Fetching the latest cloud data";
      } else {
        refs.updatedMain.textContent = state.refreshStarting && !(refresh && refresh.running) ? "Starting refresh…" : "Refreshing listings…";
        refs.updatedSub.textContent = (refresh && (refresh.message || refresh.phase)) || "Contacting data sources";
      }
      refs.updatedMain.removeAttribute("title");
      return;
    }
    const checked = meta && (meta.last_checked || meta.last_updated);
    if (checked) {
      const dt = parseDate(checked);
      refs.updatedMain.textContent = "Last checked " + fmtDateTime(checked);
      const bits = [relativeTime(checked)];
      const interval = Number(meta.refresh_interval_minutes);
      if (Number.isFinite(interval) && interval > 0) {
        bits.push(interval % 60 === 0 ? "auto every " + (interval / 60) + " hr" : "auto every " + interval + " min");
      }
      if (meta.next_refresh_at) {
        const nextTime = fmtTime(meta.next_refresh_at);
        if (nextTime) bits.push("next ~" + nextTime);
      }
      refs.updatedSub.textContent = bits.filter(Boolean).join(" · ");
      if (dt) refs.updatedMain.title = dt.toLocaleString();
    } else if (state.loading) {
      refs.updatedMain.textContent = "Loading listings…";
      refs.updatedSub.textContent = STATIC_MODE ? "Loading cloud data" : "Connecting to local data";
      refs.updatedMain.removeAttribute("title");
    } else {
      refs.updatedMain.textContent = "Not updated yet";
      refs.updatedSub.textContent = STATIC_MODE ? "Click Refresh to reload the latest cloud data" : "Click Refresh to pull live listings";
      refs.updatedMain.removeAttribute("title");
    }
  }

  function applyRefreshStatus(status) {
    if (!status) return;
    if (!state.meta) state.meta = {};
    if (Object.prototype.hasOwnProperty.call(status, "last_updated")) state.meta.last_updated = status.last_updated;
    if (Object.prototype.hasOwnProperty.call(status, "last_checked")) state.meta.last_checked = status.last_checked;
    if (Object.prototype.hasOwnProperty.call(status, "refresh_interval_minutes")) state.meta.refresh_interval_minutes = status.refresh_interval_minutes;
    if (Object.prototype.hasOwnProperty.call(status, "next_refresh_at")) state.meta.next_refresh_at = status.next_refresh_at;
    if (status.refresh) state.meta.refresh = status.refresh;
    updateFreshnessUI();
    if (state.view === "sources") renderSourcesView();
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    state.pollFailures = 0;
    const tick = async () => {
      state.pollTimer = null;
      try {
        const status = await fetchJSON(API.refreshStatus);
        state.pollFailures = 0;
        applyRefreshStatus(status);
        const refresh = status && status.refresh ? status.refresh : null;
        if (refresh && refresh.running) {
          state.pollTimer = setTimeout(tick, 1500);
        } else {
          await finishRefresh(refresh || {});
        }
      } catch (error) {
        state.pollFailures += 1;
        if (state.pollFailures < 6) {
          state.pollTimer = setTimeout(tick, 1800);
        } else {
          state.pollFailures = 0;
          state.refreshBusy = false;
          state.refreshStarting = false;
          stopPolling();
          updateFreshnessUI();
          showToast("Lost contact with the local server while refreshing. Check that it is still running.", "error", 4500);
        }
      }
    };
    state.pollTimer = setTimeout(tick, 650);
  }

  async function finishRefresh(refresh) {
    state.refreshBusy = false;
    state.refreshStarting = false;
    stopPolling();
    await loadData({ skeleton: false });
    if (state.error) {
      showToast("Refresh finished, but the updated listings could not be loaded. Try again in a moment.", "error", 4500);
      return;
    }
    const phase = refresh && refresh.phase ? String(refresh.phase).toLowerCase() : "";
    const sources = refresh && Array.isArray(refresh.sources) ? refresh.sources : [];
    const problems = sources.filter((source) => source && source.status && ["partial", "error", "rate_limited"].includes(String(source.status).toLowerCase()));
    if (phase === "error") {
      showToast("Refresh hit an error. Showing the last saved listings.", "error", 5000);
    } else if (phase === "partial" || problems.length) {
      showToast("Listings updated. Some sources had a problem — open Data sources for details.", "info", 5200);
    } else {
      const count = state.meta && hasNumber(state.meta.car_count) ? Number(state.meta.car_count) : state.cars.length;
      showToast("Listings updated — " + fmtNumber(count) + " car" + (count === 1 ? "" : "s") + " in range.", "success", 4200);
    }
  }

  async function handleRefreshClick() {
    if (state.refreshBusy || state.refreshStarting) return;
    if (STATIC_MODE) {
      state.refreshStarting = true;
      updateFreshnessUI();
      await loadData({ skeleton: false });
      state.refreshStarting = false;
      updateFreshnessUI();
      if (!state.error) showToast("Loaded the latest cloud data. New listings are checked every 5 hours.", "success", 3600);
      return;
    }
    state.refreshStarting = true;
    updateFreshnessUI();
    let payload = null;
    try {
      try {
        payload = await fetchJSON(API.refresh, { method: "POST" });
      } catch (error) {
        if (error && error.status === 409) {
          payload = error.data && error.data.refresh ? error.data : { started: false, refresh: { running: true, phase: "starting", message: "A refresh is already running." } };
        } else {
          throw error;
        }
      }
      state.refreshStarting = false;
      if (payload) applyRefreshStatus(payload);
      const running = Boolean(state.meta && state.meta.refresh && state.meta.refresh.running);
      state.refreshBusy = running;
      updateFreshnessUI();
      if (running) {
        if (payload && payload.started === false) showToast("A refresh is already running. Showing its progress.", "info", 2600);
        startPolling();
      } else {
        await loadData({ skeleton: false });
        if (!state.error) showToast("Listings are up to date.", "success", 2600);
      }
    } catch (error) {
      state.refreshStarting = false;
      state.refreshBusy = false;
      updateFreshnessUI();
      showToast(error && error.message ? error.message : (STATIC_MODE ? "Could not reload the site data." : "Could not start a refresh. Check that the local server is running."), "error", 4500);
    }
  }

  /* ------------------------------------------------------------------------
     API, toasts, watchlist operations and data loading
     ------------------------------------------------------------------------ */

  async function fetchJSON(url, options) {
    const opts = Object.assign({ cache: "no-store" }, options || {});
    let response;
    try {
      response = await fetch(url, opts);
    } catch (error) {
      const wrapped = new Error(networkErrorText());
      wrapped.cause = error;
      throw wrapped;
    }
    let data = null;
    try {
      const text = await response.text();
      if (text) data = JSON.parse(text);
    } catch (error) {
      data = null;
    }
    if (!response.ok) {
      const message = data && (data.error || data.message) ? (data.error || data.message) : "Request failed (" + response.status + ")";
      const err = new Error(message);
      err.status = response.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function showToast(message, type, duration) {
    if (!refs.toastStack) return;
    while (refs.toastStack.children.length >= 3) refs.toastStack.removeChild(refs.toastStack.firstElementChild);
    const toast = document.createElement("div");
    toast.className = "toast toast-" + (type || "info");
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    toast.textContent = message;
    refs.toastStack.appendChild(toast);
    const wait = typeof duration === "number" ? duration : 3200;
    setTimeout(() => {
      toast.classList.add("is-leaving");
      setTimeout(() => toast.remove(), 230);
    }, wait);
  }

  function showErrorBanner(message) {
    if (!refs.errorBanner) return;
    refs.errorBannerText.textContent = message;
    refs.errorBanner.hidden = false;
  }

  function hideErrorBanner() {
    if (refs.errorBanner) refs.errorBanner.hidden = true;
  }

  function updateWatchTabBadge() {
    if (!refs.watchTabCount) return;
    const count = state.watchKeys.size;
    refs.watchTabCount.textContent = count > 99 ? "99+" : String(count);
    refs.watchTabCount.hidden = count === 0;
  }

  function updateWatchButtons() {
    const buttons = document.querySelectorAll('[data-action="toggle-watch"]');
    buttons.forEach((button) => {
      const key = button.dataset.key;
      const watching = state.watchKeys.has(key);
      const title = button.dataset.watchTitle || "this car";
      button.classList.toggle("is-watching", watching);
      button.setAttribute("aria-pressed", watching ? "true" : "false");
      button.setAttribute("aria-label", (watching ? "Remove " : "Add ") + title + (watching ? " from your watchlist" : " to your watchlist"));
      const text = button.querySelector(".watch-text");
      if (text) text.textContent = watching ? "Watching" : "Watch";
    });
  }

  function setWatchButtonsDisabled(key, disabled) {
    const buttons = document.querySelectorAll('[data-action="toggle-watch"]');
    buttons.forEach((button) => {
      if (button.dataset.key === key) button.disabled = disabled;
    });
  }

  function readLocalWatchEntries() {
    try {
      const raw = window.localStorage.getItem(WATCH_STORAGE_KEY);
      const list = raw ? JSON.parse(raw) : [];
      if (!Array.isArray(list)) return [];
      return list
        .filter((entry) => entry && typeof entry.key === "string" && entry.key)
        .map((entry) => ({
          key: entry.key,
          added_at: entry.added_at || new Date().toISOString(),
          added_price: hasNumber(entry.added_price) ? Number(entry.added_price) : null,
          history: Array.isArray(entry.history)
            ? entry.history.filter((point) => point && hasNumber(point.price) && point.observed_at)
            : []
        }));
    } catch (error) {
      return [];
    }
  }

  function writeLocalWatchEntries(entries) {
    try {
      window.localStorage.setItem(WATCH_STORAGE_KEY, JSON.stringify(entries));
      return true;
    } catch (error) {
      showToast("Could not save the watchlist in this browser.", "error", 3600);
      return false;
    }
  }

  function buildLocalWatchItems(entries) {
    const checkedAt = (state.meta && (state.meta.last_checked || state.meta.last_updated)) || new Date().toISOString();
    let changed = false;
    const items = entries.map((entry) => {
      const car = state.cars.find((item) => item && item.key === entry.key) || null;
      const current = car && hasNumber(car.price) ? Number(car.price) : null;
      let history = entry.history.slice();
      if (current !== null) {
        const lastPoint = history.length ? history[history.length - 1] : null;
        if (!lastPoint || lastPoint.observed_at !== checkedAt) {
          history.push({
            observed_at: checkedAt,
            price: current,
            dealer_name: car.dealer_name || null,
            source: car.source || null,
            offer_count: Number(car.offer_count) || 1,
            basis: "snapshot"
          });
          if (history.length > 100) history = history.slice(-100);
          entry.history = history;
          changed = true;
        }
      }
      const addedPrice = hasNumber(entry.added_price) ? Number(entry.added_price) : current;
      const change = current !== null && addedPrice !== null ? current - addedPrice : null;
      const pct = change !== null && addedPrice ? Math.round((change / addedPrice) * 1000) / 10 : null;
      return {
        key: entry.key,
        car: car,
        added_at: entry.added_at,
        added_price: addedPrice,
        current_price: current,
        change_since_added: change,
        change_pct_since_added: pct,
        last_change: car ? car.price_change : null,
        history: history
      };
    });
    if (changed) writeLocalWatchEntries(entries);
    return items;
  }

  function loadLocalWatchlistState() {
    const entries = readLocalWatchEntries();
    state.watchItems = buildLocalWatchItems(entries);
    state.watchKeys = new Set(state.watchItems.map((item) => item && item.key).filter(Boolean));
    state.watchLoaded = true;
    state.watchError = null;
    state.watchLoading = false;
    updateWatchTabBadge();
    updateWatchButtons();
    renderWatchView();
    return true;
  }

  async function loadWatchlist(options) {
    const opts = options || {};
    if (opts.showLoading) {
      state.watchLoading = true;
      if (state.view === "watchlist") renderWatchView();
    }
    if (STATIC_MODE) {
      return loadLocalWatchlistState();
    }
    try {
      const data = await fetchJSON(API.watchlist);
      state.watchItems = data && Array.isArray(data.items) ? data.items : [];
      state.watchKeys = new Set(state.watchItems.map((item) => item && item.key).filter(Boolean));
      state.watchLoaded = true;
      state.watchError = null;
      state.watchLoading = false;
      updateWatchTabBadge();
      updateWatchButtons();
      renderWatchView();
      return true;
    } catch (error) {
      state.watchLoading = false;
      state.watchError = "Could not load your watchlist.";
      renderWatchView();
      if (opts.showError !== false) showToast(state.watchError, "error", 3800);
      return false;
    }
  }

  async function toggleWatch(key, forceRemove) {
    if (!key || state.watchPending.has(key)) return;
    const wasWatching = forceRemove === true || state.watchKeys.has(key);
    state.watchPending.add(key);
    setWatchButtonsDisabled(key, true);
    try {
      if (STATIC_MODE) {
        const entries = readLocalWatchEntries();
        if (wasWatching) {
          if (!writeLocalWatchEntries(entries.filter((entry) => entry.key !== key))) return;
          state.watchKeys.delete(key);
          state.watchItems = state.watchItems.filter((item) => item && item.key !== key);
          updateWatchTabBadge();
          updateWatchButtons();
          if (state.view === "watchlist") renderWatchView();
          showToast("Removed from your watchlist.", "info", 2600);
        } else {
          const car = findCarByKey(key);
          if (!car) throw new Error("That car is not in the current listings.");
          entries.unshift({
            key: key,
            added_at: new Date().toISOString(),
            added_price: hasNumber(car.price) ? Number(car.price) : null,
            history: []
          });
          if (!writeLocalWatchEntries(entries)) return;
          state.watchKeys.add(key);
          loadLocalWatchlistState();
          showToast("Added to your watchlist in this browser. Price history builds with each refresh.", "success", 3600);
        }
        return;
      }
      if (wasWatching) {
        const data = await fetchJSON(API.watchlist + "?key=" + encodeURIComponent(key), { method: "DELETE" });
        if (data && data.ok === false) throw new Error(data.error || "Could not remove this car from your watchlist.");
        state.watchKeys.delete(key);
        state.watchItems = state.watchItems.filter((item) => item && item.key !== key);
        updateWatchTabBadge();
        updateWatchButtons();
        if (state.view === "watchlist") renderWatchView();
        showToast("Removed from your watchlist.", "info", 2600);
      } else {
        const data = await fetchJSON(API.watchlist, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: key })
        });
        state.watchKeys.add(key);
        if (data && data.item) {
          state.watchItems = [data.item].concat(state.watchItems.filter((item) => item && item.key !== key));
        }
        updateWatchTabBadge();
        updateWatchButtons();
        showToast("Added to your watchlist. Price history builds with each refresh.", "success", 3600);
        await loadWatchlist({ showLoading: false, showError: false });
        if (state.view === "watchlist") renderWatchView();
      }
    } catch (error) {
      showToast(error && error.message ? error.message : "Could not update your watchlist.", "error", 4200);
    } finally {
      state.watchPending.delete(key);
      setWatchButtonsDisabled(key, false);
      updateWatchButtons();
    }
  }

  function renderAll() {
    updateStats();
    renderBrowse();
    renderWatchView();
    renderSourcesView();
    updateFreshnessUI();
    updateWatchTabBadge();
  }

  async function loadData(options) {
    const opts = options || {};
    const showSkeleton = Boolean(opts.skeleton) || (state.loading && !state.cars.length);
    if (showSkeleton) {
      state.loading = true;
      renderAll();
    }

    const fetches = [
      fetchJSON(cacheBusted(API.meta)),
      fetchJSON(cacheBusted(API.cars)),
      fetchJSON(cacheBusted(API.lastChecked))
    ];
    if (!STATIC_MODE) fetches.push(fetchJSON(API.watchlist));
    const results = await Promise.allSettled(fetches);
    const metaResult = results[0];
    const carsResult = results[1];
    const checkResult = results[2];
    const watchResult = STATIC_MODE ? null : results[3];

    let errorMessage = "";
    let metaOk = false;
    let carsOk = false;
    const mergedMeta = {};

    if (metaResult.status === "fulfilled" && metaResult.value && typeof metaResult.value === "object") {
      Object.assign(mergedMeta, metaResult.value);
      metaOk = true;
    }
    if (carsResult.status === "fulfilled" && carsResult.value && Array.isArray(carsResult.value.cars)) {
      state.cars = carsResult.value.cars;
      state.searchIndex = new Map();
      carsOk = true;
      if (carsResult.value.meta && typeof carsResult.value.meta === "object") {
        Object.assign(mergedMeta, carsResult.value.meta);
        metaOk = true;
      }
    } else {
      errorMessage = loadErrorText();
    }
    if (checkResult.status === "fulfilled" && checkResult.value && typeof checkResult.value === "object") {
      const checked = checkResult.value;
      ["last_checked", "last_updated", "next_refresh_at", "refresh_interval_minutes", "refresh_duration_seconds"].forEach((field) => {
        if (Object.prototype.hasOwnProperty.call(checked, field) && checked[field] !== null && checked[field] !== undefined) {
          mergedMeta[field] = checked[field];
        }
      });
      if (checked.last_checked) metaOk = true;
    }
    if (Object.keys(mergedMeta).length) state.meta = Object.assign({}, state.meta || {}, mergedMeta);

    if (STATIC_MODE) {
      state.watchLoaded = true;
      state.watchError = null;
    } else if (watchResult.status === "fulfilled" && watchResult.value && Array.isArray(watchResult.value.items)) {
      state.watchItems = watchResult.value.items;
      state.watchKeys = new Set(state.watchItems.map((item) => item && item.key).filter(Boolean));
      state.watchLoaded = true;
      state.watchError = null;
    } else {
      state.watchError = state.watchLoaded ? "Could not refresh your watchlist just now." : "Could not load your watchlist.";
    }

    if (!metaOk && !errorMessage) {
      errorMessage = STATIC_MODE
        ? "Could not load the app data. Check your internet connection and try again."
        : "Could not load the app data. Make sure the local server is running, then try again.";
    }
    state.error = errorMessage || null;
    if (state.error) showErrorBanner(state.error);
    else hideErrorBanner();

    state.loading = false;
    if (carsOk) {
      buildFacets();
      syncControlsFromState();
    }
    if (STATIC_MODE) loadLocalWatchlistState();
    renderAll();

    if (!STATIC_MODE && state.meta && state.meta.refresh && state.meta.refresh.running) {
      state.refreshBusy = true;
      state.refreshStarting = false;
      updateFreshnessUI();
      if (!state.pollTimer) startPolling();
    }
  }

  async function copyText(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (error) { /* fall through to legacy copy */ }
    try {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.top = "-1000px";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      area.remove();
      return ok;
    } catch (error) {
      return false;
    }
  }

  /* ------------------------------------------------------------------------
     Navigation, filter drawer, events and boot
     ------------------------------------------------------------------------ */

  const VIEWS = ["all", "best", "watchlist", "sources"];

  function parseViewFromHash() {
    const hash = String(window.location.hash || "").replace(/^#\/?/, "").toLowerCase();
    if (hash === "best" || hash === "best-price" || hash === "bestprice") return "best";
    if (hash === "watch" || hash === "watchlist") return "watchlist";
    if (hash === "sources" || hash === "data-sources") return "sources";
    return "all";
  }

  function openFilters() {
    document.body.classList.add("filters-open");
    refs.openFilters.setAttribute("aria-expanded", "true");
    refs.filtersOverlay.setAttribute("aria-hidden", "false");
    if (refs.filtersClose) refs.filtersClose.focus({ preventScroll: true });
  }

  function closeFilters(options) {
    const opts = options || {};
    const wasOpen = document.body.classList.contains("filters-open");
    document.body.classList.remove("filters-open");
    if (refs.openFilters) refs.openFilters.setAttribute("aria-expanded", "false");
    if (refs.filtersOverlay) refs.filtersOverlay.setAttribute("aria-hidden", "true");
    if (wasOpen && opts.restoreFocus !== false && refs.openFilters && refs.openFilters.getClientRects().length > 0) {
      refs.openFilters.focus({ preventScroll: true });
    }
  }

  function setView(view, options) {
    const opts = options || {};
    const next = VIEWS.includes(view) ? view : "all";
    const changed = state.view !== next;
    state.view = next;
    if (changed) {
      state.page = 1;
      cancelScheduledFilterRender();
    }

    document.querySelectorAll(".nav-tab").forEach((tab) => {
      if (tab.dataset.view === next) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    });

    const isBrowse = next === "all" || next === "best";
    refs.heroSection.hidden = !isBrowse;
    refs.browseSection.hidden = !isBrowse;
    refs.watchView.hidden = next !== "watchlist";
    refs.sourcesView.hidden = next !== "sources";

    if (opts.updateHash !== false) {
      const hash = "#" + next;
      if (window.location.hash !== hash) {
        try { window.history.replaceState(null, "", hash); } catch (error) { window.location.hash = hash; }
      }
    }

    closeFilters({ restoreFocus: false });

    if (next === "watchlist") {
      if (!state.initializing) {
        loadWatchlist({ showLoading: !state.watchLoaded && !state.loading, showError: false });
      }
      renderWatchView();
    } else if (next === "sources") {
      renderSourcesView();
    } else {
      renderBrowse();
    }

    if (opts.scroll) {
      window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
    }
  }

  function onSearchInput() {
    state.filters.q = refs.searchInput.value;
    state.page = 1;
    updateSearchClear();
    updateChips();
    updateMobileFilterCount();
    scheduleFilterRender(160);
  }

  function clearSearch() {
    refs.searchInput.value = "";
    state.filters.q = "";
    state.page = 1;
    updateSearchClear();
    cancelScheduledFilterRender();
    updateChips();
    updateMobileFilterCount();
    renderBrowse();
    refs.searchInput.focus();
  }

  async function handleGlobalClick(event) {
    const target = event.target instanceof Element ? event.target.closest("[data-action]") : null;
    if (!target) return;
    const action = target.dataset.action;

    if (action === "go-view") {
      event.preventDefault();
      setView(target.dataset.view || "all", { updateHash: true, scroll: true });
      return;
    }
    if (action === "view-details") {
      openModal(target.dataset.key);
      return;
    }
    if (action === "photo-step") {
      event.preventDefault();
      const gallery = target.closest("[data-gallery]");
      if (!gallery) return;
      const current = Number(gallery.dataset.index || 0);
      const step = Number(target.dataset.step || 0);
      updateGallery(gallery, current + step);
      return;
    }
    if (action === "photo-pick") {
      event.preventDefault();
      const holder = target.closest(".modal-body, .car-body");
      const gallery = holder ? holder.parentElement.querySelector("[data-gallery]") : document.querySelector(".modal-hero[data-gallery]");
      if (gallery) updateGallery(gallery, Number(target.dataset.index || 0));
      return;
    }
    if (action === "toggle-watch" || action === "remove-watch") {
      event.preventDefault();
      const key = target.dataset.key;
      if (action === "remove-watch") toggleWatch(key, true);
      else toggleWatch(key);
      return;
    }
    if (action === "page") {
      const page = Number(target.dataset.page);
      if (Number.isFinite(page) && page >= 1) {
        state.page = page;
        renderBrowse();
        scrollToResults();
      }
      return;
    }
    if (action === "brands-default" || action === "brands-all" || action === "brands-none") {
      let next = [];
      if (action === "brands-default") {
        next = DEFAULT_BRAND_LIST.slice();
      } else if (action === "brands-all") {
        const makes = new Set(activeCars().map((car) => car.make).filter(Boolean));
        DEFAULT_BRAND_LIST.forEach((brand) => makes.add(brand));
        next = Array.from(makes);
      }
      state.filters.brands = next;
      if (state.filters.make && next.indexOf(state.filters.make) === -1) {
        state.filters.make = "";
        state.filters.model = "";
      }
      state.page = 1;
      syncControlsFromState();
      applyFiltersNow();
      return;
    }
    if (action === "remove-filter") {
      const keys = String(target.dataset.keys || "").split(",").map((key) => key.trim()).filter(Boolean);
      removeFilterKeys(keys);
      return;
    }
    if (action === "reset-filters") {
      resetFilters();
      return;
    }
    if (action === "retry-load") {
      loadData({ skeleton: !state.cars.length });
      return;
    }
    if (action === "dismiss-error") {
      hideErrorBanner();
      return;
    }
    if (action === "retry-watchlist") {
      loadWatchlist({ showLoading: !state.watchLoaded, showError: true });
      return;
    }
    if (action === "copy-vin") {
      const vin = target.dataset.vin || "";
      copyText(vin).then((ok) => {
        showToast(ok ? "VIN copied to clipboard." : "Could not copy the VIN. Select it and copy it manually.", ok ? "success" : "error", 2600);
      });
      return;
    }
    if (action === "close-modal") {
      closeModal();
      return;
    }
    if (action === "trigger-refresh") {
      handleRefreshClick();
    }
  }

  function onKeydown(event) {
    if (event.key === "Escape") {
      if (state.modalKey) {
        event.preventDefault();
        closeModal();
        return;
      }
      if (document.body.classList.contains("filters-open")) {
        event.preventDefault();
        closeFilters();
      }
      return;
    }
    if (event.key === "Tab" && state.modalKey && refs.modalOverlay && !refs.modalOverlay.hidden) {
      const focusables = Array.from(refs.carModal.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'))
        .filter((el) => el.getClientRects().length > 0);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (event.shiftKey) {
        if (active === first || !refs.carModal.contains(active)) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last) {
        event.preventDefault();
        first.focus();
      }
    }
  }

  function bindEvents() {
    document.addEventListener("click", handleGlobalClick);
    document.addEventListener("keydown", onKeydown);
    document.addEventListener("error", (event) => {
      const target = event.target;
      if (target && target.tagName === "IMG" && target.classList.contains("car-img")) target.classList.add("is-error");
    }, true);

    refs.refreshBtn.addEventListener("click", handleRefreshClick);
    refs.modalOverlay.addEventListener("mousedown", (event) => { if (event.target === refs.modalOverlay) closeModal(); });

    refs.searchInput.addEventListener("input", onSearchInput);
    refs.searchInput.addEventListener("search", onSearchInput);
    refs.searchClear.addEventListener("click", clearSearch);

    refs.filtersForm.addEventListener("input", onFormInput);
    refs.filtersForm.addEventListener("change", onFormChange);
    refs.filtersForm.addEventListener("submit", (event) => { event.preventDefault(); applyFiltersNow(); });
    refs.resetFilters.addEventListener("click", resetFilters);
    refs.filtersApply.addEventListener("click", () => {
      applyFiltersNow();
      closeFilters({ restoreFocus: false });
    });

    refs.openFilters.addEventListener("click", openFilters);
    refs.filtersClose.addEventListener("click", () => closeFilters());
    refs.filtersOverlay.addEventListener("click", () => closeFilters());
    if (refs.moreFiltersToggle && refs.moreFilters) {
      refs.moreFiltersToggle.addEventListener("click", () => {
        const willOpen = refs.moreFilters.hidden;
        refs.moreFilters.hidden = !willOpen;
        refs.moreFiltersToggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
      });
    }

    refs.sortSelect.addEventListener("change", () => {
      state.sort = refs.sortSelect.value || "price_asc";
      state.page = 1;
      renderBrowse();
    });

    window.addEventListener("hashchange", () => {
      const view = parseViewFromHash();
      if (view !== state.view) setView(view, { updateHash: false, scroll: false });
    });
    window.addEventListener("resize", () => {
      if (window.innerWidth > 1040 && document.body.classList.contains("filters-open")) closeFilters({ restoreFocus: false });
    });
  }

  function cacheRefs() {
    refs.errorBanner = $("errorBanner");
    refs.errorBannerText = $("errorBannerText");
    refs.updatedMain = $("updatedMain");
    refs.updatedSub = $("updatedSub");
    refs.refreshBtn = $("refreshBtn");
    refs.refreshLabel = $("refreshLabel");

    refs.heroSection = $("heroSection");
    refs.browseSection = $("browseSection");
    refs.watchView = $("watchView");
    refs.sourcesView = $("sourcesView");
    refs.statCars = $("statCars");
    refs.statDealers = $("statDealers");
    refs.statMatches = $("statMatches");
    refs.statCheapest = $("statCheapest");

    refs.filtersPanel = $("filtersPanel");
    refs.filtersOverlay = $("filtersOverlay");
    refs.filtersClose = $("filtersClose");
    refs.filtersForm = $("filtersForm");
    refs.brandOptions = $("brandOptions");
    refs.brandSummary = $("brandSummary");
    refs.moreFilters = $("moreFilters");
    refs.moreFiltersToggle = $("moreFiltersToggle");
    refs.moreFiltersLabel = $("moreFiltersLabel");
    refs.openFilters = $("openFilters");
    refs.make = $("filter-make");
    refs.model = $("filter-model");
    refs.yearMin = $("filter-year-min");
    refs.yearMax = $("filter-year-max");
    refs.priceMin = $("filter-price-min");
    refs.priceMax = $("filter-price-max");
    refs.mileageMin = $("filter-mileage-min");
    refs.mileageMax = $("filter-mileage-max");
    refs.body = $("filter-body");
    refs.fuel = $("filter-fuel");
    refs.drivetrain = $("filter-drivetrain");
    refs.dealer = $("filter-dealer");
    refs.distance = $("filter-distance");
    refs.distanceOut = $("distanceOut");
    refs.resetFilters = $("resetFilters");
    refs.filtersApply = $("filtersApply");
    refs.filterCountBadge = $("filterCountBadge");

    refs.resultsTop = $("resultsTop");
    refs.viewKicker = $("viewKicker");
    refs.viewTitle = $("viewTitle");
    refs.viewDesc = $("viewDesc");
    refs.sortWrap = $("sortWrap");
    refs.fixedSort = $("fixedSort");
    refs.bestNote = $("bestNote");
    refs.sortSelect = $("sortSelect");
    refs.searchInput = $("searchInput");
    refs.searchClear = $("searchClear");
    refs.activeChips = $("activeChips");
    refs.resultsCount = $("resultsCount");
    refs.resultsFootnote = $("resultsFootnote");
    refs.browseContent = $("browseContent");
    refs.pagination = $("pagination");

    refs.watchList = $("watchList");
    refs.sourcesContent = $("sourcesContent");
    refs.watchTabCount = $("watchTabCount");

    refs.modalOverlay = $("modalOverlay");
    refs.carModal = $("carModal");
    refs.modalClose = $("modalClose");
    refs.modalContent = $("modalContent");
    refs.toastStack = $("toastStack");
  }

  function init() {
    cacheRefs();
    bindEvents();
    if (STATIC_MODE) {
      refs.refreshBtn.title = "Reload the latest cloud data";
      refs.refreshBtn.setAttribute("aria-label", "Reload the latest cloud data");
    }
    state.view = parseViewFromHash();
    state.page = 1;
    state.loading = true;
    state.initializing = true;
    setView(state.view, { updateHash: false, scroll: false });
    state.initializing = false;
    updateFreshnessUI();
    loadData({ skeleton: true });
    window.setInterval(updateFreshnessUI, 30000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
