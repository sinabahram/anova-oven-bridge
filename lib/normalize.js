'use strict';

const ENTITY_IDS = Object.freeze({
  current_temperature: 'sensor.kitchen_anova_oven_current_temperature',
  target_temperature: 'sensor.kitchen_anova_oven_target_temperature',
  mode: 'sensor.kitchen_anova_oven_mode',
  cook_stage: 'sensor.kitchen_anova_oven_cook_stage',
  door_state: 'sensor.kitchen_anova_oven_door_state',
  timer: 'sensor.kitchen_anova_oven_timer',
  connectivity: 'sensor.kitchen_anova_oven_connectivity',
  dry_temperature: 'sensor.kitchen_anova_oven_dry_temperature',
  wet_temperature: 'sensor.kitchen_anova_oven_wet_temperature',
  display_temperature: 'sensor.kitchen_anova_oven_display_temperature',
  probe_connected: 'binary_sensor.kitchen_anova_oven_probe_connected',
  probe_temperature: 'sensor.kitchen_anova_oven_probe_temperature',
  steam: 'sensor.kitchen_anova_oven_steam',
  element_power: 'sensor.kitchen_anova_oven_element_power',
  fan: 'sensor.kitchen_anova_oven_fan',
  water: 'sensor.kitchen_anova_oven_water_tanks',
  lamps: 'sensor.kitchen_anova_oven_lamps',
  cook_session: 'sensor.kitchen_anova_oven_cook_session',
  device_info: 'sensor.kitchen_anova_oven_device_information',
  data_fresh: 'binary_sensor.kitchen_anova_oven_data_fresh',
  stop_available: 'binary_sensor.kitchen_anova_oven_stop_available',
  last_command: 'sensor.kitchen_anova_oven_last_command',
  door_open: 'binary_sensor.kitchen_anova_oven_door_open',
  app_control_available: 'binary_sensor.kitchen_anova_oven_app_control_available',
  authentication: 'sensor.kitchen_anova_oven_authentication',
  active_stage: 'sensor.kitchen_anova_oven_active_stage',
  camera_streaming: 'binary_sensor.kitchen_anova_oven_camera_streaming',
  camera: 'camera.kitchen_anova_oven',
});

function controlPayloads(state, auth, camera, nowIso) {
  const cook = state && (state.cook || (state.state && state.state.cook));
  const doorClosed = state && state.nodes && state.nodes.door && state.nodes.door.closed;
  return {
    door_open: { state: doorClosed === false ? 'on' : doorClosed === true ? 'off' : 'unavailable', attributes: { friendly_name: 'Kitchen Anova Oven Door Open', device_class: 'door', updated: nowIso } },
    app_control_available: { state: auth && auth.state === 'app' ? 'on' : 'off', attributes: { friendly_name: 'Kitchen Anova Oven App Control Available', updated: nowIso } },
    authentication: { state: auth && auth.state ? auth.state : 'unavailable', attributes: { friendly_name: 'Kitchen Anova Oven Authentication', expires_at: auth && auth.expiresAt ? new Date(auth.expiresAt * 1000).toISOString() : null, generation: auth && auth.generation || null, updated: nowIso } },
    active_stage: { state: cook && Number.isInteger(cook.activeStageIndex) ? `${cook.activeStageIndex + 1}` : 'unavailable', attributes: { friendly_name: 'Kitchen Anova Oven Active Stage', stage_count: cook && Array.isArray(cook.stages) ? cook.stages.length : null, stage_mode: cook && cook.activeStageMode || null, updated: nowIso } },
    camera_streaming: { state: camera && camera.streaming ? 'on' : 'off', attributes: { friendly_name: 'Kitchen Anova Oven Camera Streaming', no_intentional_retention: true, updated: nowIso } },
  };
}

module.exports = { ENTITY_IDS, controlPayloads };
