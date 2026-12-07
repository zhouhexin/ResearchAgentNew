<script setup lang="ts">
import {computed,ref} from 'vue'
import {api,mode} from '../api'
import {buildOllamaEndpoint,readOllamaAddress} from '../api/ollama-address'
import {session} from '../api/session'
import type {ModelConfiguration,ModelConfigurationState,ModelProvider} from '../types/model-configuration'

const emit=defineEmits<{saved:[]}>()
const visible=computed(()=>mode()==='api'&&(!session.enabled||session.user?.role==='admin'))
const state=ref<ModelConfigurationState>()
const draft=ref<ModelConfiguration>()
const ollamaAddress=ref(readOllamaAddress(''))
const apiKey=ref('')
const keepKey=computed(()=>!!draft.value?.endpoint&&state.value?.api_key_endpoint===draft.value.endpoint)
const loading=ref(false)
const saving=ref(false)
const error=ref('')
const notice=ref('')
const thinking=computed({
  get:()=>draft.value?.thinking===null?'default':String(draft.value?.thinking),
  set:(value:string)=>{if(draft.value)draft.value.thinking=value==='default'?null:value==='true'},
})

function show(value:ModelConfigurationState){
  state.value=value
  setDraft(value.settings)
}

function setDraft(settings:ModelConfiguration){
  apiKey.value=''
  draft.value={...settings}
  if(settings.provider==='ollama')ollamaAddress.value=readOllamaAddress(settings.endpoint)
}

async function load(){
  loading.value=true
  error.value=''
  notice.value=''
  try{show(await api.modelConfiguration())}
  catch(e){error.value=(e as Error).message}
  finally{loading.value=false}
}

function open(event:Event){
  if((event.currentTarget as HTMLDetailsElement).open&&!state.value&&!loading.value)void load()
}

function selectProvider(provider:ModelProvider){
  if(!draft.value||!state.value)return
  if(provider===state.value.settings.provider){
    setDraft(state.value.settings)
  }else{
    setDraft({...draft.value,provider,model:'',endpoint:provider==='codex'?'':provider==='openai'
      ?state.value.openai_endpoint||'':'http://127.0.0.1:11434/api/chat',thinking:null,output_tokens:null})
  }
}

function submit(){
  if(!draft.value)return
  const settings={...draft.value,output_tokens:draft.value.output_tokens||null}
  try{
    if(settings.provider==='ollama')settings.endpoint=buildOllamaEndpoint(ollamaAddress.value,settings.endpoint)
  }catch(e){
    notice.value=''
    error.value=(e as Error).message
    return
  }
  void save(settings)
}

async function save(settings:ModelConfiguration|null){
  if(!state.value||saving.value)return
  saving.value=true
  error.value=''
  notice.value=''
  try{
    const key=settings?.provider==='openai'?(apiKey.value.trim()||undefined):undefined
    show(await api.saveModelConfiguration(settings,state.value.revision,key))
    notice.value=settings?'模型配置已保存，新的网页任务将使用此配置。':'已恢复服务端环境默认值。'
    emit('saved')
  }catch(e){error.value=(e as Error).message}
  finally{saving.value=false}
}
</script>

<template>
 <details v-if="visible" class="panel settings-panel model-configuration" @toggle="open">
  <summary>模型配置</summary>
  <p v-if="loading" role="status">正在读取配置…</p>
  <p v-if="error" class="error-text" role="alert">{{error}}</p>
  <el-button v-if="!draft&&!loading" @click="load">重新读取</el-button>
  <form v-if="draft&&state&&!loading" @submit.prevent="submit">
   <p v-if="state.environment_error" class="error-text">{{state.environment_error}}</p>
   <p v-else class="note">{{state.source==='env'?'当前使用服务端环境配置。':'当前使用网页保存的共享配置。'}} 保存后用于新发起的网页任务。</p>
   <div class="model-fields">
    <label>连接方式
     <el-select :model-value="draft.provider" aria-label="模型提供方" @change="selectProvider">
      <el-option label="Ollama 原生接口" value="ollama"/>
      <el-option label="闭源模型 API（OpenAI 兼容）" value="openai"/>
      <el-option label="本机 Codex 登录" value="codex"/>
     </el-select>
    </label>
    <label>模型标识<input v-model.trim="draft.model" required maxlength="200" autocomplete="off"></label>
    <template v-if="draft.provider==='ollama'">
     <label>IP 地址<input v-model.trim="ollamaAddress.host" required placeholder="127.0.0.1" autocomplete="off"></label>
     <label>端口<input v-model.number="ollamaAddress.port" type="number" required min="1" max="65535" step="1"></label>
     <label>协议
      <el-select v-model="ollamaAddress.protocol" aria-label="Ollama 协议">
       <el-option label="HTTP" value="http:"/>
       <el-option label="HTTPS" value="https:"/>
      </el-select>
     </label>
    </template>
    <template v-else-if="draft.provider==='openai'">
     <label>API 地址
      <input v-model.trim="draft.endpoint" type="url" required autocomplete="off" placeholder="https://api.example.com/v1">
     </label>
     <label>API Key
      <input v-model="apiKey" type="password" maxlength="4096" autocomplete="new-password"
       :required="!keepKey" :placeholder="keepKey?'已配置，留空保留':'输入此地址对应的 API Key'">
     </label>
    </template>
    <label>请求超时（秒）<input v-model.number="draft.read_timeout" type="number" required min="0.1" step="any"></label>
    <label v-if="draft.provider!=='codex'">额外重试次数<input v-model.number="draft.retries" type="number" required min="0"></label>
    <label>结构化输出
     <el-select v-model="draft.method" aria-label="结构化输出">
      <el-option label="JSON Schema" value="json_schema"/>
      <el-option label="函数调用" value="function_calling"/>
     </el-select>
    </label>
    <label v-if="draft.provider==='openai'&&keepKey&&!state.web_api_key_configured&&!apiKey">HTTP 传输
     <el-select v-model="draft.http_backend" aria-label="HTTP 传输">
      <el-option label="SDK" value="sdk"/>
      <el-option label="requests" value="requests"/>
     </el-select>
    </label>
    <label v-if="draft.provider!=='codex'">最大输出 Token
     <input v-model.number="draft.output_tokens" type="number" min="1" :placeholder="draft.provider==='ollama'?'默认 512':'服务默认值'">
    </label>
    <template v-if="draft.provider==='ollama'">
     <label>上下文 Token<input v-model.number="draft.num_ctx" type="number" required min="1"></label>
     <label>温度<input v-model.number="draft.temperature" type="number" required min="0" step="any"></label>
    </template>
    <label v-if="draft.provider!=='codex'">默认思考模式
     <el-select v-model="thinking" aria-label="默认思考模式">
      <el-option :label="draft.provider==='ollama'?'默认关闭':'服务默认值'" value="default"/>
      <el-option label="开启" value="true"/>
      <el-option label="关闭" value="false"/>
     </el-select>
    </label>
   </div>
   <p v-if="draft.provider==='ollama'" class="note">接口路径为 /api/chat。支持公网 IPv4、默认本机接口或服务端环境中配置的地址。</p>
   <p v-else-if="draft.provider==='openai'" class="note">填写服务商提供的 OpenAI 兼容基础地址。网页填写的 API Key 通过 HTTPS 发送给此地址。</p>
   <p v-else class="note">使用运行后端的系统账号所登录的 Codex。</p>
   <div class="button-row">
    <el-button type="primary" native-type="submit" :loading="saving">保存模型配置</el-button>
    <el-button v-if="state.source==='web'" :disabled="saving" @click="save(null)">恢复环境默认值</el-button>
    <el-button :disabled="saving" @click="load">重新读取</el-button>
   </div>
   <p v-if="notice" role="status" class="note">{{notice}}</p>
  </form>
 </details>
</template>

<style scoped>
.model-configuration{grid-column:1/-1}
summary{cursor:pointer;font-size:17px;font-weight:600}
form{margin-top:16px}
.model-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin:16px 0}
.model-fields label{display:grid;gap:6px;color:#465469;font-size:13px}
.model-fields input{width:100%;min-width:0;padding:7px 10px;border:1px solid #dcdfe6;border-radius:4px;font:inherit;color:inherit;background:transparent}
.model-fields input:read-only{background:#f5f7fa}
.model-fields input:focus-visible{outline:2px solid #409eff;outline-offset:1px}
</style>
