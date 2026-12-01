import {defineStore} from 'pinia'
import {ref,computed} from 'vue'
import {api,mode} from '../api'
import {session} from '../api/session'
import {readStorage} from '../api/utils'
import type {TaskInfo} from '../types/research'
export const useTaskStore=defineStore('tasks',()=>{const tasks=ref<Record<string,TaskInfo>>({}),error=ref('');const pending=new Set<string>();const key=()=>`rp-task-ids-${mode()}${session.user?':'+session.user.id:''}`;let timer:ReturnType<typeof setTimeout>|undefined;let failures=0,stopped=false,generation=0;
const active=computed(()=>Object.values(tasks.value).filter(t=>['queued','running'].includes(t.status)));
function savedIds(){return session.enabled?[...pending]:readStorage<string[]>(key(),[])}
function persist(){const ids=active.value.map(t=>t.id);if(session.enabled){pending.clear();ids.forEach(id=>pending.add(id))}else localStorage.setItem(key(),JSON.stringify(ids))}
async function refresh(){if(stopped)return;const current=generation;try{const ids=[...new Set([...active.value.map(t=>t.id),...savedIds()])];for(const id of ids){const task=await api.task(id);if(current!==generation)return;tasks.value[id]=task}error.value='';failures=0;persist()}catch(e){if(current!==generation)return;error.value=(e as Error).message;failures++}if(!stopped&&failures<5&&(active.value.length||savedIds().length))timer=setTimeout(refresh,document.hidden?10000:Math.min(2500*2**failures,20000))}
async function track(id:string){const ids=savedIds();if(session.enabled)pending.add(id);else if(!ids.includes(id))localStorage.setItem(key(),JSON.stringify([...ids,id]));clearTimeout(timer);stopped=false;await refresh()}
function resume(){stopped=false;failures=0;clearTimeout(timer);void refresh()}
function stop(){stopped=true;generation++;clearTimeout(timer)}
function reset(){stop();pending.clear();tasks.value={};error.value=''}
return{tasks,error,active,track,resume,stop,reset}})
