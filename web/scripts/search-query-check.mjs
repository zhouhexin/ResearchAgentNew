import assert from 'node:assert/strict'
import {mkdir, readFile} from 'node:fs/promises'
import path from 'node:path'
import {compileScript, parse} from '@vue/compiler-sfc'
import {build} from 'esbuild'

await mkdir('test-results', {recursive:true})
const bundle = path.resolve('test-results/search-query.mjs')
await build({
  stdin: {resolveDir:process.cwd(), contents:`
    export {createRenderer, h, nextTick} from 'vue'
    export {createMemoryHistory, createRouter} from 'vue-router'
    export {api} from './src/api/index.ts'
    export {default as SearchView} from './src/views/SearchView.vue'
    export {default as VenueSearch} from './src/components/VenueSearchWorkspace.vue'
  `}, outfile:bundle, bundle:true, platform:'node', format:'esm', packages:'external',
  define:{'import.meta.env':'{}'}, plugins:[{name:'vue-search-test', setup(builder) {
    builder.onLoad({filter:/\.vue$/}, async ({path:file}) => {
      const {descriptor} = parse(await readFile(file, 'utf8'), {filename:file})
      const source = descriptor.scriptSetup ? compileScript(descriptor, {id:file, inlineTemplate:true}).content
        : 'export default {render:()=>null}'
      return {contents:source, loader:'ts', resolveDir:path.dirname(file)}
    })
  }}],
})

globalThis.localStorage = {getItem: () => 'api'}
const {createRenderer, h, nextTick, createMemoryHistory, createRouter, api, SearchView, VenueSearch} = await import(bundle)
const node = (tag, text='') => ({tag, text, props:{}, children:[], parent:null})
const walk = root => [root, ...root.children.flatMap(walk)]
const text = root => root.text + root.children.map(text).join('')
const detach = child => {
  if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
  child.parent = null
}
const renderer = createRenderer({
  createElement:node, createText:value=>node('#text',value), createComment:()=>node('#comment'),
  setText:(entry,value)=>{entry.text=value}, setElementText:(entry,value)=>{entry.text=value;entry.children=[]},
  patchProp:(entry,key,_,value)=>{entry.props[key]=value}, parentNode:entry=>entry.parent,
  nextSibling:entry=>entry.parent?.children[entry.parent.children.indexOf(entry)+1], remove:detach,
  insert(entry,parent,anchor) {
    detach(entry)
    entry.parent=parent
    parent.children.splice(anchor?parent.children.indexOf(anchor):parent.children.length,0,entry)
  },
})
async function flush() {
  for (let attempt=0; attempt<3; attempt++) {
    await nextTick()
    await new Promise(resolve=>setImmediate(resolve))
  }
}
async function mount(component, initialPath = '/search') {
  const router = createRouter({history:createMemoryHistory(), routes:[{path:'/search',component},
    {path:'/:pathMatch(.*)*',component:{render:()=>null}}]})
  const app = renderer.createApp({render:()=>h(component)}).use(router)
  const input = numeric => ({props:['modelValue'], setup(props,{attrs,emit}) { return () => h('input', {
    ...attrs, value:props.modelValue, onInput:value=>{
      emit('update:modelValue', numeric ? Number(value) : value)
      if (numeric) emit('change', Number(value))
    },
  })}})
  app.component('ElInput', input(false)).component('ElInputNumber', input(true))
  for (const [componentName, tag] of [['ElButton','button'], ['ElRadioGroup','div'], ['ElRadioButton','span'],
    ['ElCheckbox','span'], ['ElSelect','div'], ['ElOption','span'], ['ElEmpty','div'], ['ElDrawer','div'],
    ['ElIcon','span'], ['ElTag','span'], ['ElPagination','div'], ['ElSkeleton','div']]) {
    app.component(componentName, {render() { return h(tag, this.$attrs, this.$slots.default?.()) }})
  }
  await router.push(initialPath)
  const root = node('root')
  app.mount(root)
  await flush()
  return {root, router, close:()=>app.unmount()}
}

const preparations = [], arxivSearches = [], venueSearches = []
api.startSearchQuery = async (description,source) => {preparations.push({description,source});return {task_id:'query-task'}}
api.task = async () => ({status:'succeeded',search_query_result:{query:'"monocular depth estimation"',start_year:2023,end_year:null}})
api.search = async params => {arxivSearches.push(params);return {items:[],total:0,page:1,page_size:20}}
api.venues = async () => ({items:[{slug:'cvpr',acronym:'CVPR',name:'CVPR',venue_type:'conference'}]})
api.venueSearch = async params => {venueSearches.push(params);return {items:[],total:0,page:1,page_size:5,notice:''}}

const field = (view, label) => walk(view.root).find(entry=>entry.tag==='input' && entry.props['aria-label']===label)
const description = '找 2023 年以来的单目深度论文'
let view = await mount(SearchView)
const submit = () => walk(view.root).find(entry=>entry.tag==='form').props.onSubmit({preventDefault(){}})
field(view,'研究关键词').props.onInput(description)
await submit()
await flush()
assert.equal(arxivSearches[0].q, '"monocular depth estimation"')
assert.equal(arxivSearches[0].start_year, 2023)
field(view,'arXiv 英文检索词').props.onInput('stereo depth')
await submit()
assert.equal(arxivSearches[1].q, 'stereo depth')
assert.equal(preparations.length, 1)
field(view,'研究关键词').props.onInput('id:2501.12345')
await submit()
assert.equal(arxivSearches[2].q, 'id:2501.12345')
assert.equal(arxivSearches[2].start_year, undefined)
assert.equal(preparations.length, 1)
view.close()

view = await mount(VenueSearch)
field(view,'顶刊顶会关键词').props.onInput(description)
field(view,'会议起始年份').props.onInput('2021')
field(view,'会议截止年份').props.onInput('2022')
await flush()
await walk(view.root).find(entry=>entry.tag==='button' && text(entry)==='检索论文').props.onClick()
assert.equal(venueSearches[0].query, '"monocular depth estimation"')
assert.equal(venueSearches[0].venues, 'cvpr')
assert.deepEqual([venueSearches[0].start_year, venueSearches[0].end_year], [2021, 2022])
assert.deepEqual(preparations.map(item=>item.source), ['arxiv', 'venues'])
view.close()

view = await mount(SearchView)
api.task = async () => ({status:'failed',error:{message:'模型连接失败'}})
field(view,'研究关键词').props.onInput(description)
await submit()
await flush()
assert.match(text(view.root), /模型连接失败/)
assert.equal(arxivSearches.length, 3)
field(view,'arXiv 英文检索词').props.onInput('depth estimation')
await submit()
assert.equal(arxivSearches[3].q, 'depth estimation')
assert.equal(preparations.length, 3)
view.close()

api.task = async () => ({status:'succeeded',search_query_result:{query:'monocular depth estimation',start_year:2023,end_year:null}})
view = await mount(SearchView)
field(view,'研究关键词').props.onInput(description)
await submit()
const inferredPath = view.router.currentRoute.value.fullPath
assert.equal(view.router.currentRoute.value.query.year_mode, 'inferred')
view.close()

view = await mount(SearchView, inferredPath)
assert.equal(arxivSearches.at(-1).start_year, 2023)
api.task = async () => ({status:'succeeded',search_query_result:{query:'stereo depth estimation',start_year:2025,end_year:null}})
field(view,'研究关键词').props.onInput('找 2025 年以来的双目深度论文')
await submit()
assert.equal(arxivSearches.at(-1).start_year, 2025)
field(view,'起始年份').props.onInput('2021')
await submit()
const manualPath = view.router.currentRoute.value.fullPath
assert.equal(view.router.currentRoute.value.query.year_mode, undefined)
view.close()

view = await mount(SearchView, manualPath)
field(view,'研究关键词').props.onInput('找 2025 年以来的语义分割论文')
await submit()
assert.equal(arxivSearches.at(-1).start_year, 2021)
view.close()
console.log('PASS Chinese descriptions, editable keywords, venue filters, direct identifiers, retry fallback and restored year filters')
