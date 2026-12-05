'use strict';

const crypto = require('node:crypto');
const catalog = require('./presets.json');

class PresetError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

class CookSpecError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function cookInvalid(code) {
  throw new CookSpecError(code);
}

function exactKeys(value, allowed, code) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) cookInvalid(code);
  if (Object.keys(value).some((key) => !allowed.includes(key))) cookInvalid(code);
}

function celsius(temperature) {
  exactKeys(temperature, ['value', 'unit'], 'temperature_invalid');
  if (!Number.isFinite(temperature.value) || !['C', 'F'].includes(temperature.unit)) {
    cookInvalid('temperature_invalid');
  }
  return temperature.unit === 'C' ? temperature.value : (temperature.value - 32) * 5 / 9;
}

// Fan speed is an integer percent. The public Oven 2 integration protocol exposes fan_speed as
// 0..100 and the vendor examples send 75 and 100; only 100 has been physically exercised here.
const FAN_MIN = 0;
const FAN_MAX = 100;
const ELEMENT_NAMES = ['top', 'bottom', 'rear'];
const REAR_ONLY = Object.freeze({ top: false, bottom: false, rear: true });

function fanValid(fan) {
  return Number.isInteger(fan) && fan >= FAN_MIN && fan <= FAN_MAX;
}

// Accepts an explicit three-boolean object, plus the legacy 'rear' shorthand for catalog stages.
function elementFlags(elements, catalogShorthand = true) {
  if (elements === 'rear') return catalogShorthand ? { ...REAR_ONLY } : null;
  if (!elements || typeof elements !== 'object' || Array.isArray(elements)) return null;
  const keys = Object.keys(elements);
  if (keys.length !== ELEMENT_NAMES.length || ELEMENT_NAMES.some((name) => typeof elements[name] !== 'boolean')) {
    return null;
  }
  return { top: elements.top, bottom: elements.bottom, rear: elements.rear };
}

// Rear heat with the fan off is prohibited by the vendor manual (Oven 2 manual p33).
function rearRequiresFan(flags, fan) {
  return flags.rear && fan === 0;
}

// ---- Forgiving front end for typed cooks -----------------------------------
// A request names what the cook wants; everything it leaves out is filled in
// here, and combinations the oven cannot run are resolved instead of refused.
// Every change made on the caller's behalf is listed in `adjusted`.
// Styles marked (live) were started on the appliance and confirmed by it.
const STYLES = Object.freeze({
  bake: { mode: 'dry', elements: 'top+bottom', fan: 0 },
  convection: { mode: 'dry', elements: 'rear', fan: 100 },
  broil: { mode: 'dry', elements: 'top', fan: 0, temperature_c: 250 },
  bottom: { mode: 'dry', elements: 'bottom', fan: 33 },
  'air-fry': { mode: 'dry', elements: 'top+rear', fan: 100 },
  steam: { mode: 'dry', elements: 'rear', fan: 100, temperature_c: 100,
    humidity: { mode: 'steam-percentage', percent: 100 } },
  'steam-bake': { mode: 'dry', elements: 'rear', fan: 100,
    humidity: { mode: 'steam-percentage', percent: 30 } },
  'sous-vide': { mode: 'wet', elements: 'rear', fan: 100,
    humidity: { mode: 'relative-humidity', percent: 100 } },
  proof: { mode: 'wet', elements: 'rear', fan: 100, temperature_c: 30,
    humidity: { mode: 'relative-humidity', percent: 70 } },
  dehydrate: { mode: 'dry', elements: 'rear', fan: 100, temperature_c: 57 },
  'keep-warm': { mode: 'dry', elements: 'rear', fan: 100, temperature_c: 65 },
});
const STYLE_ALIASES = Object.freeze({
  conventional: 'bake', 'regular-bake': 'bake', 'conventional-bake': 'bake', 'top-bottom': 'bake',
  'top-and-bottom': 'bake', reheat: 'bake', toast: 'bake',
  roast: 'convection', 'convection-bake': 'convection', 'convection-roast': 'convection',
  'fan-bake': 'convection', fan: 'convection',
  grill: 'broil', 'top-heat': 'broil', 'top-only': 'broil',
  'bottom-heat': 'bottom', 'bottom-bake': 'bottom', 'bottom-only': 'bottom',
  airfry: 'air-fry', 'air-fryer': 'air-fry',
  'full-steam': 'steam', 'steam-cook': 'steam',
  'steam-roast': 'steam-bake', combi: 'steam-bake', 'combi-steam': 'steam-bake',
  'steam-assist': 'steam-bake',
  sousvide: 'sous-vide', 'sous-vide-mode': 'sous-vide', 'wet-bulb': 'sous-vide',
  proofing: 'proof', dehydrator: 'dehydrate',
  warm: 'keep-warm', hold: 'keep-warm', warming: 'keep-warm',
});
const ELEMENT_COMBINATION_LIMIT = { bottomOnlyMaxC: 230, wetMaxC: 100 };

function plainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function styleKey(value) {
  if (typeof value !== 'string') return null;
  const key = value.trim().toLowerCase().replace(/[\s_]+/g, '-');
  if (Object.hasOwn(STYLES, key)) return key;
  return Object.hasOwn(STYLE_ALIASES, key) ? STYLE_ALIASES[key] : null;
}

// 'top+bottom', 'rear', 'top, rear' or an object naming some of the three
// elements with booleans; anything not named is off. Returns null when the
// value is not one of those forms, leaving the strict check to refuse it.
function parseElements(value) {
  if (typeof value === 'string') {
    const names = value.toLowerCase().split(/[^a-z]+/).filter((name) => name && name !== 'and' && name !== 'only');
    if (!names.length || names.some((name) => !ELEMENT_NAMES.includes(name))) return null;
    return { top: names.includes('top'), bottom: names.includes('bottom'), rear: names.includes('rear') };
  }
  if (!plainObject(value)) return null;
  const keys = Object.keys(value);
  if (!keys.length || keys.some((key) => !ELEMENT_NAMES.includes(key) || typeof value[key] !== 'boolean')) {
    return null;
  }
  return { top: value.top === true, bottom: value.bottom === true, rear: value.rear === true };
}

function relaxStage(input) {
  if (!plainObject(input)) return { stage: input, style: null, notes: [] };
  const stage = { ...input };
  const notes = [];
  let key = null;
  let style = null;
  if (stage.style !== undefined) {
    key = styleKey(stage.style);
    if (!key) cookInvalid('style_unknown');
    style = STYLES[key];
    delete stage.style;
  }
  if (stage.steam !== undefined) {
    if (stage.humidity !== undefined) cookInvalid('humidity_invalid');
    stage.humidity = { percent: stage.steam };
    delete stage.steam;
  }
  if (stage.mode === undefined) stage.mode = style ? style.mode : 'dry';
  if (stage.temperature === undefined && style && style.temperature_c !== undefined) {
    stage.temperature = { value: style.temperature_c, unit: 'C' };
    notes.push('temperature_defaulted_for_style');
  }
  if (stage.humidity === undefined && style && style.humidity && style.mode === stage.mode) {
    stage.humidity = { ...style.humidity };
  }
  if (plainObject(stage.humidity)) {
    const humidity = { ...stage.humidity };
    if (humidity.mode === undefined) {
      humidity.mode = stage.mode === 'wet' ? 'relative-humidity' : 'steam-percentage';
    } else if (humidity.mode === 'relative-humidity' && stage.mode === 'dry') {
      humidity.mode = 'steam-percentage';
      notes.push('humidity_mode_set_to_steam_percentage');
    }
    stage.humidity = humidity;
  }
  const given = parseElements(stage.elements);
  if (given) {
    stage.elements = given;
  } else if (stage.elements === undefined) {
    if (style) {
      stage.elements = parseElements(style.elements);
    } else if (stage.fan === 0) {
      stage.elements = { top: true, bottom: true, rear: false };
      notes.push('elements_set_to_top_and_bottom_for_fan_off');
    }
  }
  if (stage.fan === undefined && style) stage.fan = style.fan;
  // Two fan rules are applied on the caller's behalf; any other fan value is
  // sent as asked. Rear heat with the fan off is prohibited by the vendor manual.
  // Steam with the fan below 100 is refused by the oven's cloud: measured
  // 2026-12-05, top and bottom heat, fan 0, steam 10 percent came back denied.
  const flags = parseElements(stage.elements) || (stage.elements === undefined ? REAR_ONLY : null);
  const steaming = plainObject(stage.humidity) && stage.humidity.percent > 0;
  if (flags && flags.rear && stage.fan === 0) {
    stage.fan = FAN_MAX;
    notes.push('fan_set_to_100_for_rear_element');
  } else if (steaming && Number.isInteger(stage.fan) && stage.fan < FAN_MAX) {
    stage.fan = FAN_MAX;
    notes.push('fan_set_to_100_for_steam');
  }
  if (plainObject(stage.timer) && stage.timer.start === undefined) {
    stage.timer = { ...stage.timer, start: 'when-preheated' };
  }
  return { stage, style: key, notes };
}

function styleCatalog() {
  return Object.entries(STYLES).map(([name, style]) => ({
    style: name,
    mode: style.mode,
    elements: style.elements,
    fan: style.fan,
    ...(style.humidity ? { humidity: { ...style.humidity } } : {}),
    ...(style.temperature_c !== undefined ? { default_temperature_c: style.temperature_c } : {}),
    aliases: Object.keys(STYLE_ALIASES).filter((alias) => STYLE_ALIASES[alias] === name),
  }));
}

function normalizeCookSpec(candidate) {
  exactKeys(candidate, ['stages', 'when_done'], 'cook_spec_invalid');
  if (candidate.when_done !== undefined && !['off', 'hold'].includes(candidate.when_done)) {
    cookInvalid('when_done_invalid');
  }
  if (!Array.isArray(candidate.stages) || candidate.stages.length < 1 || candidate.stages.length > 5) {
    cookInvalid('cook_spec_invalid');
  }
  const stages = candidate.stages.map((raw, index) => {
    const { stage, style, notes } = relaxStage(raw);
    exactKeys(
      stage,
      ['mode', 'temperature', 'timer', 'humidity', 'probe', 'exit_temperature', 'fan', 'elements'],
      'stage_field_unsupported',
    );
    if (!['dry', 'wet'].includes(stage.mode)) cookInvalid('mode_invalid');
    const cavityC = celsius(stage.temperature);
    if (cavityC < 25 || cavityC > 250) cookInvalid('temperature_out_of_range');
    if (stage.mode === 'wet' && cavityC > ELEMENT_COMBINATION_LIMIT.wetMaxC) cookInvalid('temperature_out_of_range');
    const fan = stage.fan === undefined ? FAN_MAX : stage.fan;
    if (!fanValid(fan)) cookInvalid('fan_invalid');
    const elements = stage.elements === undefined ? { ...REAR_ONLY } : elementFlags(stage.elements, false);
    if (!elements) cookInvalid('elements_invalid');
    // The oven runs one or two elements at a time, never all three or none.
    if ((elements.top && elements.bottom && elements.rear) || !(elements.top || elements.bottom || elements.rear)) {
      cookInvalid('elements_invalid');
    }
    if (elements.bottom && !elements.top && !elements.rear && cavityC > ELEMENT_COMBINATION_LIMIT.bottomOnlyMaxC) {
      cookInvalid('temperature_out_of_range');
    }
    if (rearRequiresFan(elements, fan)) cookInvalid('rear_requires_fan');
    const normalized = {
      title: `Typed ${stage.mode} stage ${index + 1}`,
      bulb: stage.mode,
      cavity_c: cavityC,
      fan,
      elements,
      vent: 'closed',
    };
    if (stage.timer !== undefined) {
      exactKeys(stage.timer, ['seconds', 'start'], 'timer_invalid');
      if (!Number.isInteger(stage.timer.seconds) || stage.timer.seconds < 60 ||
          stage.timer.seconds > 86400 || !['immediately', 'when-preheated'].includes(stage.timer.start)) {
        cookInvalid('timer_invalid');
      }
      normalized.duration_s = stage.timer.seconds;
      normalized.timer_start = stage.timer.start;
    }
    if (stage.humidity !== undefined) {
      exactKeys(stage.humidity, ['mode', 'percent'], 'humidity_invalid');
      if (!['relative-humidity', 'steam-percentage'].includes(stage.humidity.mode) ||
          !Number.isFinite(stage.humidity.percent) || stage.humidity.percent < 0 ||
          stage.humidity.percent > 100) {
        cookInvalid('humidity_invalid');
      }
      if (stage.humidity.mode === 'relative-humidity' && stage.mode !== 'wet') {
        cookInvalid('humidity_mode_invalid');
      }
      normalized.humidity = { mode: stage.humidity.mode, percent: stage.humidity.percent };
    }
    if (stage.probe !== undefined) {
      const probeC = celsius(stage.probe);
      if (probeC < 30 || probeC > 100 || probeC >= cavityC) cookInvalid('probe_target_invalid');
      normalized.probe_c = probeC;
    }
    if (stage.timer !== undefined && stage.probe !== undefined) cookInvalid('timer_probe_conflict');
    if (stage.exit_temperature !== undefined) {
      if (stage.exit_temperature !== true) cookInvalid('exit_temperature_invalid');
      if (stage.timer !== undefined || stage.probe !== undefined) cookInvalid('stage_exit_conflict');
      normalized.exit_temperature = true;
    }
    if (style) normalized.style = style;
    if (notes.length) normalized.adjusted = notes;
    return normalized;
  });
  if (candidate.when_done !== 'off') return { stages };
  // Switching off needs something to end the last stage: its timer or its probe target.
  const last = stages[stages.length - 1];
  if (last.duration_s === undefined && last.probe_c === undefined) {
    last.adjusted = [...(last.adjusted || []), 'when_done_off_ignored_without_timer_or_probe'];
    return { stages };
  }
  return { stages, when_done: 'off' };
}

function invalid() {
  throw new PresetError('preset_catalog_invalid');
}

function validateStage(stage) {
  if (!stage || !['dry', 'wet'].includes(stage.bulb)) invalid();
  if (!Number.isFinite(stage.cavity_c) || stage.cavity_c < 25 || stage.cavity_c > 250) invalid();
  if (stage.duration_s !== undefined && (!Number.isInteger(stage.duration_s) || stage.duration_s < 60 || stage.duration_s > 86400)) invalid();
  if (stage.duration_s !== undefined && !['immediately', 'when-preheated'].includes(stage.timer_start)) invalid();
  if (stage.humidity !== undefined) {
    if (!stage.humidity || !['relative-humidity', 'steam-percentage'].includes(stage.humidity.mode)) invalid();
    if (!Number.isFinite(stage.humidity.percent) || stage.humidity.percent < 0 || stage.humidity.percent > 100) invalid();
  }
  if (stage.probe_c !== undefined && (!Number.isFinite(stage.probe_c) || stage.probe_c < 30 || stage.probe_c > 100 || stage.probe_c >= stage.cavity_c)) invalid();
  if (!fanValid(stage.fan) || stage.vent !== 'closed') invalid();
  const flags = elementFlags(stage.elements);
  if (!flags || rearRequiresFan(flags, stage.fan)) invalid();
  if (stage.duration_s !== undefined && stage.probe_c !== undefined) invalid();
}

function validateCatalog(candidate) {
  if (!Array.isArray(candidate) || candidate.length < 1) invalid();
  const ids = new Set();
  const routes = new Set();
  for (const preset of candidate) {
    if (!preset || typeof preset.id !== 'string' || typeof preset.route !== 'string' || typeof preset.entity_id !== 'string' || typeof preset.alias !== 'string' || typeof preset.title !== 'string') invalid();
    if (ids.has(preset.id) || routes.has(preset.route)) invalid();
    ids.add(preset.id);
    routes.add(preset.route);
    if (!Array.isArray(preset.stages) || preset.stages.length < 1 || preset.stages.length > 5) invalid();
    for (const stage of preset.stages) validateStage(stage);
  }
  return true;
}

// Body of the typed temperature route: { temperature: { value, unit } } and
// nothing else. The same conversion and cavity range as a typed START stage.
function normalizeTemperature(candidate) {
  exactKeys(candidate, ['temperature'], 'temperature_invalid');
  const value = celsius(candidate.temperature);
  if (value < 25 || value > 250) cookInvalid('temperature_out_of_range');
  return { celsius: value };
}

// Body of the in-place adjust route: any of temperature, steam, fan, elements.
function whenDone(candidate) {
  if (candidate.when_done === undefined) return undefined;
  if (!['off', 'hold'].includes(candidate.when_done)) cookInvalid('when_done_invalid');
  return candidate.when_done;
}

function normalizeAdjust(candidate) {
  exactKeys(candidate, ['temperature', 'steam', 'fan', 'elements', 'when_done'], 'adjust_invalid');
  const changes = {};
  if (whenDone(candidate)) changes.whenDone = candidate.when_done;
  if (candidate.temperature !== undefined) {
    const value = celsius(candidate.temperature);
    if (value < 25 || value > 250) cookInvalid('temperature_out_of_range');
    changes.celsius = value;
  }
  if (candidate.steam !== undefined) {
    if (!Number.isFinite(candidate.steam) || candidate.steam < 0 || candidate.steam > 100) {
      cookInvalid('humidity_invalid');
    }
    changes.steam = candidate.steam;
  }
  if (candidate.fan !== undefined) {
    if (!fanValid(candidate.fan)) cookInvalid('fan_invalid');
    changes.fan = candidate.fan;
  }
  if (candidate.elements !== undefined) {
    const flags = parseElements(candidate.elements);
    if (!flags || (flags.top && flags.bottom && flags.rear) || !(flags.top || flags.bottom || flags.rear)) {
      cookInvalid('elements_invalid');
    }
    changes.elements = flags;
  }
  if (!Object.keys(changes).length) cookInvalid('adjust_invalid');
  return changes;
}

// The oven's own countdown. 359940 s (99 h 59 min) is the vendor maximum.
// `when_done` optionally says what the cook does when it ends.
function normalizeTimer(candidate) {
  // `seconds` sets the time left; `add_seconds` adds to it. One of the two, never both.
  exactKeys(candidate, ['seconds', 'add_seconds', 'when_done'], 'timer_invalid');
  const field = candidate.add_seconds === undefined ? 'seconds' : 'add_seconds';
  const value = candidate[field];
  if (field === 'add_seconds' && candidate.seconds !== undefined) cookInvalid('timer_invalid');
  if (!Number.isInteger(value) || value < 1 || value > 359940) cookInvalid('timer_invalid');
  const end = whenDone(candidate);
  return { [field]: value, ...(end ? { when_done: end } : {}) };
}

function normalizeLamp(candidate) {
  exactKeys(candidate, ['on'], 'lamp_invalid');
  if (typeof candidate.on !== 'boolean') cookInvalid('lamp_invalid');
  return { on: candidate.on };
}

validateCatalog(catalog);

function condition(stage) {
  return { [`nodes.temperatureBulbs.${stage.bulb}.current.celsius`]: { '>=': stage.cavity_c } };
}

function compileStage(stage, uuid) {
  const flags = elementFlags(stage.elements);
  const action = {
    type: 'cook',
    fan: { speed: stage.fan },
    heatingElements: { top: { on: flags.top }, bottom: { on: flags.bottom }, rear: { on: flags.rear } },
    exhaustVent: { state: 'closed' },
    temperatureBulbs: { mode: stage.bulb, [stage.bulb]: { setpoint: { celsius: stage.cavity_c } } },
  };
  const entry = {};
  const exit = {};
  if (stage.humidity) {
    action.steamGenerators = stage.humidity.mode === 'relative-humidity'
      ? { mode: stage.humidity.mode, relativeHumidity: { setpoint: stage.humidity.percent } }
      : { mode: stage.humidity.mode, steamPercentage: { setpoint: stage.humidity.percent } };
  }
  if (stage.duration_s !== undefined) {
    action.timer = { initial: stage.duration_s };
    if (stage.timer_start === 'when-preheated') {
      action.timer.entry = { conditions: { and: condition(stage) } };
      Object.assign(entry, condition(stage));
    }
    exit['nodes.timer.mode'] = { '=': 'completed' };
  } else if (stage.probe_c !== undefined) {
    action.temperatureProbe = { setpoint: { celsius: stage.probe_c } };
    entry['nodes.temperatureProbe.connected'] = { '=': true };
    exit['nodes.temperatureProbe.current.celsius'] = { '>=': stage.probe_c };
  } else if (stage.exit_temperature === true) {
    Object.assign(exit, condition(stage));
  }
  const encoded = {
    id: uuid(),
    do: action,
    exit: { conditions: { and: exit } },
    title: stage.title,
    description: '',
    rackPosition: 3,
  };
  if (Object.keys(entry).length) encoded.entry = { conditions: { and: entry } };
  return encoded;
}

// The oven's own stop stage: last in a cook, it switches the oven to idle with
// every element and the fan off once the stage before it exits.
function stopStage(uuid) {
  return {
    id: uuid(),
    do: {
      type: 'stop',
      fan: { speed: 0 },
      heatingElements: { top: { on: false }, bottom: { on: false }, rear: { on: false } },
      exhaustVent: { state: 'closed' },
      temperatureBulbs: { mode: 'dry', dry: { setpoint: { celsius: 25 } } },
    },
    exit: { conditions: { and: {} } },
    title: 'Off',
    description: '',
    rackPosition: 3,
  };
}

function compilePreset(id, cookerId, uuid = () => crypto.randomUUID()) {
  const preset = catalog.find((item) => item.id === id);
  if (!preset || typeof cookerId !== 'string' || !cookerId) throw new PresetError('preset_unavailable');
  return compileCook({ stages: preset.stages }, cookerId, uuid, preset.title);
}

function compileCook(cook, cookerId, uuid = () => crypto.randomUUID(), title = 'Typed Anova cook') {
  if (!cook || !Array.isArray(cook.stages) || cook.stages.length < 1 || cook.stages.length > 5 ||
      typeof cookerId !== 'string' || !cookerId) {
    cookInvalid('cook_spec_invalid');
  }
  for (const stage of cook.stages) validateStage(stage);
  const requestId = uuid();
  const cookId = uuid();
  const stages = cook.stages.map((stage) => compileStage(stage, uuid));
  // Measured on the appliance 2026-12-05: when the stage before it exits, a
  // stop stage puts the oven in idle with every element and the fan off. Without
  // one the oven holds the last stage's temperature after its timer ends.
  if (cook.when_done === 'off') stages.push(stopStage(uuid));
  return {
    command: 'CMD_APO_START',
    requestId,
    payload: {
      id: cookerId,
      type: 'CMD_APO_START',
      payload: {
        stages,
        cookId,
        cookerId,
        cookableId: '',
        title,
        type: 'oven_v2',
        originSource: 'android',
        cookableType: 'manual',
      },
    },
  };
}

function catalogSummary() {
  return catalog.map(({ id, route, entity_id, alias }) => ({ id, route, entity_id, alias }));
}

module.exports = {
  catalog,
  catalogSummary,
  compileCook,
  compilePreset,
  normalizeAdjust,
  normalizeCookSpec,
  normalizeLamp,
  normalizeTemperature,
  normalizeTimer,
  stopStage,
  styleCatalog,
  validateCatalog,
};
