'use strict';

class HomeAssistantPublisher {
  constructor(baseUrl, token, entityIds, options = {}) {
    this.baseUrl = String(baseUrl || '').replace(/\/+$/, '');
    this.token = token;
    this.entityIds = entityIds;
    this.fetch = options.fetch || globalThis.fetch;
    this.timeoutMs = options.timeoutMs || 10_000;
  }

  async put(key, payload) {
    const entityId = this.entityIds[key];
    if (!entityId) throw new Error('home_assistant_entity_unknown');
    const response = await this.fetch(`${this.baseUrl}/api/states/${entityId}`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${this.token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(this.timeoutMs),
    });
    await response.arrayBuffer();
    if (!response.ok) throw new Error(`home_assistant_http_${response.status}`);
  }
}

module.exports = { HomeAssistantPublisher };
