export type ModelProvider = 'ollama' | 'openai' | 'codex'

export interface ModelConfiguration {
  provider: ModelProvider
  model: string
  endpoint: string
  read_timeout: number
  retries: number
  method: 'json_schema' | 'function_calling'
  thinking: boolean | null
  output_tokens: number | null
  http_backend: 'sdk' | 'requests'
  num_ctx: number
  temperature: number
}

export interface ModelConfigurationState {
  settings: ModelConfiguration
  source: 'web' | 'env'
  revision: string | null
  openai_endpoint: string
  api_key_configured: boolean
  api_key_endpoint: string
  web_api_key_configured: boolean
  environment_error: string | null
}
