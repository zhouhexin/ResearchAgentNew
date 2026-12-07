import assert from 'node:assert/strict'
import test from 'node:test'
import {buildOllamaEndpoint, readOllamaAddress} from '../src/api/ollama-address.ts'

test('preloads and saves separate Ollama IP and port fields', () => {
  const saved = 'http://8.8.8.8:34176/api/chat'
  const address = readOllamaAddress(saved)
  assert.deepEqual(address, {protocol: 'http:', host: '8.8.8.8', port: 34176})
  assert.equal(buildOllamaEndpoint({...address, host: '1.1.1.1', port: 18080}, saved),
    'http://1.1.1.1:18080/api/chat')
})

test('keeps the existing endpoint spelling for the default HTTPS port', () => {
  const saved = 'https://ollama.example:443/api/chat'
  const address = readOllamaAddress(saved)
  assert.equal(address.port, 443)
  assert.equal(buildOllamaEndpoint(address, saved), saved)
  assert.equal(buildOllamaEndpoint({...address, host: '2001:db8::1', port: 11434}, saved),
    'https://[2001:db8::1]:11434/api/chat')
})

test('rejects invalid ports and full URLs in the IP field', () => {
  const address = {protocol: 'http:' as const, host: '8.8.8.8', port: 11434}
  assert.throws(() => buildOllamaEndpoint({...address, port: 65536}, ''), /端口须为/)
  assert.throws(() => buildOllamaEndpoint({...address, port: 1.5}, ''), /端口须为/)
  assert.throws(() => buildOllamaEndpoint({...address, host: 'http://8.8.8.8:11434/api/chat'}, ''), /IP 地址栏/)
})
