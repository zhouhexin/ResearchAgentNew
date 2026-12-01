import axios from 'axios'
export class ApiFailure extends Error {constructor(public code:string,message:string,public status?:number,public reason?:string){super(message)}}
export const http=axios.create({baseURL:import.meta.env.VITE_API_BASE_URL||'/api/v1',timeout:30000,headers:{Accept:'application/json'}})
let csrfToken: () => string | null = () => null
let sessionExpired: () => void = () => undefined
export function setSessionHeaders(csrf: () => string | null, expired: () => void) {
  csrfToken = csrf
  sessionExpired = expired
}
http.interceptors.request.use(config => {
  const csrf = csrfToken()
  if (csrf && !['get', 'head', 'options'].includes(config.method || 'get')) {
    config.headers.set('X-Lab-CSRF', csrf)
  }
  return config
})
http.interceptors.response.use(r=>r,e=>{if(e.response?.status===401&&!e.config?.url?.startsWith('/auth/'))sessionExpired();const error=e.response?.data?.error;const detail=e.response?.data?.detail;return Promise.reject(new ApiFailure(error?.code||detail?.code||e.code||'NETWORK_ERROR',error?.message||(typeof detail==='string'?detail:detail?.message)||(e.response?.status===429?'请求过于频繁，请稍后重试':e.response?.status===404?'未找到对应记录':e.response?.status===422?'请求参数不符合要求':e.code==='ECONNABORTED'?'请求超时，请重试':'无法连接服务，请确认后端已启动'),e.response?.status,error?.reason||detail?.reason))})
