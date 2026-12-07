interface OllamaAddress {
  protocol: 'http:' | 'https:'
  host: string
  port: number
}

export function readOllamaAddress(endpoint: string): OllamaAddress {
  try {
    const url = new URL(endpoint)
    if ((url.protocol === 'http:' || url.protocol === 'https:') && url.pathname === '/api/chat') {
      return {
        protocol: url.protocol,
        host: url.hostname.replace(/^\[|\]$/g, ''),
        port: url.port ? Number(url.port) : url.protocol === 'https:' ? 443 : 80,
      }
    }
  } catch {
    // 空配置可直接从表单录入。
  }
  return {protocol: 'http:', host: '', port: 11434}
}

export function buildOllamaEndpoint(address: OllamaAddress, previousEndpoint: string): string {
  const {protocol, host, port} = address
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error('端口须为 1 到 65535 之间的整数。')
  }
  const authority = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host
  const endpoint = `${protocol}//${authority}:${port}/api/chat`
  try {
    if (!/^(?:[\w.-]+|\[[0-9a-f:.]+\])$/i.test(authority)) throw new Error()
    new URL(endpoint)
  } catch {
    throw new Error('请在 IP 地址栏填写 IP 或主机名。')
  }
  const previous = readOllamaAddress(previousEndpoint)
  if (previous.protocol === protocol && previous.host === host && previous.port === port) {
    return previousEndpoint
  }
  return endpoint
}
