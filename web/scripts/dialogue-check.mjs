import assert from 'node:assert/strict'
import {readFile, mkdir} from 'node:fs/promises'
import path from 'node:path'
import {parse, compileScript} from '@vue/compiler-sfc'
import {build} from 'esbuild'

await mkdir('test-results', {recursive:true})
await build({
  stdin: {
    resolveDir: process.cwd(), loader:'js', contents:`
      import {createRenderer, h, nextTick} from 'vue'
      import {createPinia} from 'pinia'
      import {createMemoryHistory, createRouter} from 'vue-router'
      import AgentView from './src/views/AgentView.vue'
      import {api} from './src/api/index.ts'
      import {session} from './src/api/session.ts'
      export {createRenderer, h, nextTick, createPinia, createMemoryHistory, createRouter, AgentView, api, session}
    `,
  },
  outfile:'test-results/dialogue.mjs', bundle:true, platform:'node', format:'esm',
  packages:'external', define:{'import.meta.env':'{}'},
  plugins:[{name:'dialogue-interaction', setup(builder) {
    builder.onLoad({filter:/\.vue$/}, async ({path:file}) => {
      if (file.endsWith('/ResearchPlanWorkspace.vue')) {
        return {contents:"import {h} from 'vue';export default {render:()=>h('p','手动计划工具')}",loader:'js'}
      }
      const {descriptor}=parse(await readFile(file,'utf8'),{filename:file})
      return {contents:compileScript(descriptor,{id:file,inlineTemplate:true}).content,loader:'ts',resolveDir:path.dirname(file)}
    })
  }}],
})
const {createRenderer, h, nextTick, createPinia, createMemoryHistory, createRouter, AgentView, api, session} =
  await import(path.resolve('test-results/dialogue.mjs'))

globalThis.Document = class Document {}
globalThis.ShadowRoot = class ShadowRoot {}
globalThis.localStorage = {getItem: () => 'api'}
const node = (tag, text='') => ({tag, text, props:{}, listeners:{}, children:[], parent:null,
  getRootNode(){ return this.parent?.getRootNode() || this },
  addEventListener(name, listener){ this.listeners[name]=listener }})
const walk = value => [value, ...value.children.flatMap(walk)]
const text = value => value.text + value.children.map(text).join('')
const find = (root, tag, label) => walk(root).find(value => value.tag===tag && (!label || text(value).includes(label)))
const flush = async () => {
  for (let i=0; i<5; i++) {
    await nextTick()
    await new Promise(resolve=>setImmediate(resolve))
  }
}
const renderer = createRenderer({
  createElement:node, createText:value=>node('#text',value), createComment:value=>node('#comment',value),
  setText:(element,value)=>{element.text=value},
  setElementText:(element,value)=>{element.text=value;element.children=[]},
  patchProp:(element,key,_old,value)=>{element.props[key]=value},
  parentNode:element=>element.parent, nextSibling:element=>element.parent?.children[element.parent.children.indexOf(element)+1],
  remove:element=>{
    if (element.parent) element.parent.children.splice(element.parent.children.indexOf(element),1)
    element.parent=null
  },
  insert(element,parent,anchor){
    if (element.parent) element.parent.children.splice(element.parent.children.indexOf(element),1)
    element.parent=parent
    parent.children.splice(anchor?parent.children.indexOf(anchor):parent.children.length,0,element)
  },
})
let snapshots
const replies = []
const memoryChoices = []
const source = {evidence_id:'P2:E5',paper_id:2,paper_title:'A Method',page_number:4,document_id:8,start_char:10,end_char:26,text:'The full source.'}
let sopSelection
api.startDialogue = async (message, requestId, useMemory, useLabMemory, sop) => {
  assert.ok(requestId)
  memoryChoices.push([useMemory,useLabMemory])
  sopSelection = sop
  snapshots = {id:'dialogue-one',status:'waiting',stage:'等待你的回复',messages:[
    {role:'user',text:message},{role:'assistant',text:'是否同意补搜？'}],
    pending:{id:'confirm-id',kind:'external',question:'是否同意补搜？'},budget:{max_calls:100},calls_used:4}
  return {task_id:snapshots.id}
}
api.dialogueRun = async id => {
  assert.equal(id, snapshots.id)
  return structuredClone(snapshots)
}
api.replyDialogue = async (id,body) => {
  replies.push({id,body})
  snapshots = {...snapshots,status:'partial',pending:null,plan_id:'research-plan',result:{
    claims:[{statement:'这是一条已核验的结论。',evidence_ids:[source.evidence_id]}],
    evidence:{[source.evidence_id]:source},paper_ids:[2],gaps:['需补充能耗对照。'],draft_id:'review_draft_test',
  }}
  return {task_id:id}
}
async function mount(location) {
  const root=node('root')
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/agent',component:AgentView},
    ...['/reviews','/settings','/tasks','/memory','/sops'].map(path=>({path,component:{render:()=>null}}))]})
  const app=renderer.createApp({render:()=>h(AgentView)})
  app.use(createPinia()).use(router)
  app.component('ElButton',{props:['loading'],setup:(_,ctx)=>()=>h('button',ctx.attrs,ctx.slots.default?.())})
  await router.push(location)
  app.mount(root)
  await flush()
  return {root,router,close:()=>app.unmount()}
}

let view = await mount('/agent')
assert.ok(find(view.root,'textarea'))
assert.doesNotMatch(text(view.root),/手动计划工具/)
const field = find(view.root,'textarea')
field.value='比较文献库中的论文。'
field.listeners.input({target:field})
await flush()
find(view.root,'form').props.onSubmit({preventDefault(){}})
await flush()
assert.equal(view.router.currentRoute.value.query.runId,'dialogue-one')
assert.match(text(view.root),/是否同意补搜/)
view.close()

view = await mount('/agent?runId=dialogue-one')
find(view.root,'button','用已有材料交付').props.onClick()
await flush()
assert.equal(replies[0].body.action,'local_only')
assert.equal(replies[0].body.prompt_id,'confirm-id')
assert.match(text(view.root),/需补充能耗对照/)
assert.ok(find(view.root,'button','[1，第4页]'))
assert.equal(find(view.root,'a','查看待核验的综述草稿').props.href,'/reviews?draftId=review_draft_test')
await view.router.push('/agent?runId=dialogue-one&planId=research-plan')
await flush()
assert.match(text(view.root),/手动计划工具/)
assert.equal(find(view.root,'a','返回科研对话').props.href,'/agent?runId=dialogue-one')
view.close()

session.enabled = true
session.user = {id:'member',username:'tester',role:'member'}
view = await mount('/agent')
assert.equal(find(view.root,'a','管理').props.href,'/memory')
const checkbox = find(view.root,'input')
const labCheckbox = walk(view.root).find(value => value.props.id === 'use-lab-memory')
assert.equal(checkbox.checked, false)
assert.equal(labCheckbox.checked, false)
checkbox.checked = true
checkbox.listeners.change({target:checkbox})
const labField = find(view.root,'textarea')
labField.value = '继续比较文献库中的论文。'
labField.listeners.input({target:labField})
await flush()
find(view.root,'form').props.onSubmit({preventDefault(){}})
await flush()
assert.deepEqual(memoryChoices,[[false,false],[true,false]])
view.close()

view = await mount('/agent')
const labOnly = walk(view.root).find(value => value.props.id === 'use-lab-memory')
labOnly.checked = true
labOnly.listeners.change({target:labOnly})
const publicField = find(view.root,'textarea')
publicField.value = '核对深度估计的实验条件。'
publicField.listeners.input({target:publicField})
await flush()
find(view.root,'form').props.onSubmit({preventDefault(){}})
await flush()
assert.deepEqual(memoryChoices.at(-1),[false,true])
view.close()

view = await mount('/agent?sop=builtin_compare&revision=1&preview=1')
assert.match(text(view.root),/候选试跑/)
assert.equal(walk(view.root).find(value => value.props.id === 'use-lab-memory'),undefined)
const selection = find(view.root,'input')
selection.value = 'P23，P24'
selection.listeners.input({target:selection})
const query = find(view.root,'textarea')
query.value = '比较两个方法的实验条件。'
query.listeners.input({target:query})
await flush()
find(view.root,'form').props.onSubmit({preventDefault(){}})
await flush()
assert.deepEqual(sopSelection,{id:'builtin_compare',revision:1,preview:true,paper_ids:[23,24]})
view.close()
process.stdout.write('科研对话交互通过\n')
