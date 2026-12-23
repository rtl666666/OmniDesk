const $=id=>document.getElementById(id)
const feed=$('feed'), menu=$('menu'), composer=$('composer')
let user,token=sessionStorage.omnidesk||'',conv=sessionStorage.conv||null,timer,busy=false
const roles={buyer:'顾客服务',support:'人工客服',admin:'商城管理'}
const labels={refunding:'退款核对中',reconcile:'核对退款回执',return:'退货',exchange:'换货',ticket:'人工工单',cancel:'撤销申请',pending:'待接单',reviewing:'处理中',completed:'已完成',rejected:'已拒绝',closed:'已关闭',cancelled:'已撤销',awaiting_return:'等待寄回',received:'已收货',needs_info:'需要补充材料',claim:'接单',approve:'同意寄回',reject:'拒绝',reply:'回复',close:'关闭',request_info:'要求补充',supply:'提交说明',receive:'确认收货',complete:'模拟完成',published:'已发布',archived:'已归档',review:'待审核',failed:'解析失败',parsing:'解析中',internal:'内部',public:'公开',delivered:'已签收',shipped:'运输中',unpaid:'待付款'}
const name=k=>labels[k]||k
function el(parent,tag,text='',cls=''){
 const node=document.createElement(tag);node.className=cls;node.textContent=text;parent.append(node);return node
}
const row=p=>el(p,'div','','row')
const tile=(p=feed)=>el(p,'div','','tile')
const msg=(text,mine=false)=>el(feed,'div',text,'bubble'+(mine?' mine':''))
function notify(e){$('toast').hidden=false;$('toast').textContent=e.message||String(e);clearTimeout(timer);timer=setTimeout(()=>$('toast').hidden=true,4200)}
window.addEventListener('unhandledrejection',e=>notify(e.reason))
function btn(p,label,fn,cls=''){
 const b=el(p,'button',label,cls);b.type='button'
 b.onclick=async()=>{b.disabled=true;try{await fn(b)}catch(e){notify(e)}finally{b.disabled=false}}
 return b
}
async function request(path,body,method=body?'POST':'GET'){
 const form=body instanceof FormData
 const res=await fetch(path,{method,headers:{...(token?{Authorization:'Bearer '+token}:{}),...(form?{}:{'Content-Type':'application/json'})},body:form?body:JSON.stringify(body)})
 if(!res.ok){const v=await res.json().catch(()=>({}));throw Error(typeof v.detail==='string'?v.detail:'请求未成功，请检查输入及权限')}
 return res
}
async function api(...a){return (await request(...a)).json()}
function page(title,chat=false){
 $('top').replaceChildren();feed.replaceChildren();composer.hidden=!chat
 el($('top'),'h2',title)
}
async function start(){
 user=await api('/auth/me')
 $('welcome').hidden=true;$('desk').hidden=false;$('account').replaceChildren()
 el($('account'),'span',user.username)
 btn($('account'),'退出',async()=>{await api('/auth/logout',{});sessionStorage.clear();location.reload()})
 $('identity').textContent=user.username;$('role').textContent=roles[user.role]
 if(user.role==='buyer')btn(menu,'智能咨询',chat)
 btn(menu,user.role==='buyer'?'我的售后':'售后与工单',cases)
 if(user.role==='support')btn(menu,'内部资料检索',staffSearch)
 if(user.role==='admin'){
  btn(menu,'商品知识库',library)
  el(menu,'a','售后规则与评测 ↗').href='/quality/console'
  btn(menu,'检索与客服评测',evaluation)
  btn(menu,'异常样本审核',()=>reviewCases())
  btn(menu,'工具与追踪',metrics)
  btn(menu,'分派与异常恢复',queues)
  await library()
 }else if(user.role==='buyer')await chat()
 else await cases()
}
$('login').onsubmit=async e=>{
 e.preventDefault()
 const result=await api('/auth/login',{username:$('username').value,password:$('password').value})
 sessionStorage.omnidesk=token=result.access_token;$('password').value='';await start()
}
if(token)start().catch(()=>{sessionStorage.clear();token=''})
async function chat(){
 page('智能咨询',true)
 btn($('top'),'新对话',()=>{conv=null;sessionStorage.removeItem('conv');return chat()})
 msg('你好，我是 OmniDesk。可以上传商品照片，也可以直接告诉我你遇到的问题。')
 const quick=row(feed)
 for(const q of ['对比 A100 和 A200','A100 连不上蓝牙','查物流','ORD10001 申请换货','转人工客服'])btn(quick,q,()=>ask(q))
 if(conv)for(const t of await api('/history/'+conv)){msg(t.message,true);msg(t.response)}
 feed.scrollTop=feed.scrollHeight
}
$('photo').onchange=()=>{
 const f=$('photo').files[0];$('attachment').replaceChildren()
 if(f)btn($('attachment'),f.name+' ×',()=>{$('photo').value='';$('attachment').replaceChildren()})
}
composer.onsubmit=e=>{e.preventDefault();ask($('message').value.trim()||($('photo').files.length?'请识别商品':''))}
async function ask(q){
 if(!q||busy)return
 busy=true;msg(q,true);$('message').value=''
 const answer=msg('正在查询…');feed.scrollTop=feed.scrollHeight
 try{
  let image_id=''
  const file=$('photo').files[0]
  if(file&&!/转人工|^人工$|真人|赔偿|投诉|太差了|骗人|起诉/.test(q)){
   const fd=new FormData();fd.append('file',file)
   answer.textContent='正在识别图片…'
   const photo=await api('/images?consent='+$('consent').checked,fd)
   image_id=photo.image_id
   $('photo').value='';$('attachment').replaceChildren();$('consent').checked=false
  }
  if(file&&!image_id){$('photo').value='';$('attachment').replaceChildren();$('consent').checked=false;notify('已优先联系人工，未上传附件')}
  const res=await request('/chat/stream',{message:q,conv_id:conv,image_id})
  const reader=res.body.pipeThrough(new TextDecoderStream()).getReader()
  let buf='',data,lines=[]
  while(true){
   const {done,value}=await reader.read();if(done)break
   buf+=value
   const blocks=buf.split('\n\n');buf=blocks.pop()
   for(const block of blocks){
    const [event,raw]=block.split('\ndata: ');const v=JSON.parse(raw)
    if(event==='event: error')throw Error(v)
    if(event==='event: status')answer.textContent=v
    if(event==='event: line'){lines.push(v);answer.textContent=lines.join('\n')}
    if(event==='event: result')data=v
   }
  }
  if(!data)throw Error('连接中断，请重新查询')
  sessionStorage.conv=conv=data.conv_id
  if(!answer.isConnected)return
  answer.textContent=data.response
  const c=data.cards
  if(data.outcome==='partial')el(feed,'small','仅部分查询完成，请核实后重试')
  if(data.outcome==='clarify'&&data.intent==='OTHER')btn(feed,'联系人工客服',()=>ask('人工'))
  for(const p of (c.candidates||c.products||[]).slice(0,5)){
   const r=row(feed)
   if(['A100','A200','K100','C100'].includes(p.model))el(r,'img','','thumb').src='/catalog/'+p.model+'.png'
   btn(r,p.model+' '+(p.title||'查看候选商品'),()=>ask(p.model+' 详情'))
  }
  for(const o of c.orders||[])btn(feed,o.id+' · '+name(o.status),()=>ask(o.id))
  if(['return','exchange'].includes(data.intent)&&c.order?.items.length>1&&!c.confirmation)for(const i of c.order.items)btn(feed,i.sku+' × '+i.units,()=>ask(c.order.id+' '+i.sku+' '+(data.action==='apply'?'申请':'能否')+name(data.intent)+(data.entities.quantity>0?data.entities.quantity+'件':'')))
  if(c.eligibility?.eligible&&data.action==='consult')btn(feed,'申请'+name(data.intent),()=>ask(c.order.id+' '+c.eligibility.sku+' 申请'+name(data.intent)+c.eligibility.quantity+'件'))
  if(c.confirmation)confirmCard(c.confirmation)
  if(c.handoff?.case_id)btn(feed,'查看人工工单',()=>detail(c.handoff.case_id),'primary')
  if(c.cases||c.handoff?.state==='queued')btn(feed,'查看售后记录',cases)
  for(const s of data.sources){
   const d=el(feed,'details');el(d,'summary',s.title+' · v'+s.version+(s.page?' / 第 '+s.page+' 页':''))
   el(d,'p',s.content)
   if(s.has_image)btn(d,'查看图示',async b=>{await preview(d,'/sources/'+s.id);b.remove()})
  }
  const reactions=row(feed)
  el(reactions,'small','请求 '+data.request_id)
  for(const helpful of [true,false])btn(reactions,helpful?'有帮助':'未解决',async()=>{
    const saved=await api('/feedback/'+data.request_id,{helpful})
    if(saved.handoff){reactions.textContent=saved.response;btn(reactions,'查看售后记录',cases);return}
    reactions.textContent='谢谢反馈'
    if(!helpful)btn(reactions,'转人工客服',()=>ask('转人工客服'))
  },'tiny')
 }catch(e){answer.textContent=e.message}
 finally{busy=false;feed.scrollTop=feed.scrollHeight}
}
function confirmCard(p){
 const block=tile();el(block,'b',name(p.kind)+' · 等待你确认')
 el(block,'p',[p.order_id,p.sku,p.quantity?p.quantity+' 件 · ¥'+(p.amount_cents/100).toFixed(2):'',p.reason,p.image_id?'附带图片凭证':''].filter(Boolean).join(' / '))
 btn(block,'确认'+name(p.kind),async()=>{
  const v=await api('/confirm',{token:p.token,kind:p.kind})
  block.textContent=name(v.state)+' · '+v.case_id+' '
  btn(block,'查看进度',()=>detail(v.case_id))
 },'primary')
 btn(block,'暂不处理',()=>block.remove())
 block.scrollIntoView({block:'nearest'})
}
async function preview(p,path){
 const im=el(p,'img');im.style.maxWidth='100%'
 im.src=URL.createObjectURL(await (await request(path)).blob())
 im.onload=()=>URL.revokeObjectURL(im.src)
}
async function cases(){
 page(user.role==='buyer'?'我的售后':'售后与工单')
 btn($('top'),'刷新',cases)
 const data=await api('/cases')
 if(!data.cases.length)msg('暂无售后申请或人工工单。')
 for(const c of data.cases){
  const d=tile()
  el(d,'b',(c.urgency===2?'优先接待 · ':'')+name(c.kind)+' · '+name(c.state)+'  '+c.order_id)
  el(d,'p',c.buyer+'  /  '+c.reason)
  btn(d,'查看详情 →',()=>detail(c.id))
 }
}
async function detail(id){
 const c=await api('/cases/'+id)
 page(name(c.kind)+' · '+name(c.state))
 btn($('top'),'返回列表',cases)
 const d=tile()
 el(d,'b',[c.buyer,c.order_id,c.sku,c.policy,c.amount?'¥'+c.amount:''].filter(Boolean).join(' · '))
 el(d,'p',c.reason);el(d,'small',c.id)
 if(c.quantity)el(d,'p',c.quantity+' 件 · 分摊后金额 ¥'+(c.amount_cents/100).toFixed(2))
 if(user.role==='admin'&&c.state==='pending')btn(d,'分派给当前负载最低的客服',async()=>{
   const v=await api('/cases/'+id+'/assign',{});notify('已分派给 '+v.handler);await detail(id)
 })
 if(user.role==='admin'&&c.state==='refunding')btn(d,'核对退款回执',async()=>{await api('/cases/'+id+'/action',{action:'reconcile'});await detail(id)})
 if(c.resolution)el(d,'b',c.resolution.operation==='replacement'?' · 已模拟换新':' · 模拟原路退款 ¥'+c.resolution.amount)
 if(c.evidence)await preview(d,'/images/'+c.evidence+'?case_id='+id)
 for(const e of c.events)el(feed,'p',e.actor+' · '+name(e.status)+' · '+name(e.note))
 const input=el(feed,'textarea');input.placeholder='填写处理意见或补充说明'
 const r=row(feed)
 const actions={pending:['claim'],reviewing:c.kind==='ticket'?['reply','request_info','close']:['reply','request_info','approve','reject'],awaiting_return:['receive'],received:['complete']}
 for(const action of (user.role==='buyer'?(c.state==='needs_info'?['supply']:[]):actions[c.state]||[])){
  btn(r,name(action),async()=>{await api('/cases/'+id+'/action',{action,note:input.value});await detail(id)})
 }
 if(user.role==='buyer'&&['pending','reviewing','needs_info'].includes(c.state))btn(r,'撤销申请',async()=>confirmCard(await api('/cases/'+id+'/cancel',{})))
 if(!r.childElementCount)input.hidden=true
 if(user.role==='admin'&&['closed','completed'].includes(c.state)){
  const d=tile()
  el(d,'b','整理 FAQ 候选 · 仅提交脱敏后的内容')
  const q=el(d,'textarea'),a=el(d,'textarea')
  q.placeholder='改写为通用问题，移除用户信息'
  a.placeholder='经核实的通用处理方式'
  btn(d,'送交知识库审核',async()=>{
   await api('/cases/'+id+'/faq',{question:q.value,answer:a.value})
   notify('已加入解析队列，审核发布后才能检索');await library()
  })
 }
}
async function library(){
 page('商品知识库');btn($('top'),'刷新',library)
 const upload=tile(),r=row(upload)
 const f=el(r,'input');f.type='file'
 const model=el(r,'input');model.placeholder='商品型号，如 A100'
 const version=el(r,'input');version.placeholder='版本号'
 const vis=el(r,'select')
 for(const v of ['internal','public'])el(vis,'option',name(v)).value=v
 const group=el(r,'input');group.placeholder='内部权限组（可选）';group.maxLength=48
 const mode=el(r,'select')
 for(const [v,l] of [['','生成式 · 商品资料'],['privacy','原文 · 隐私条款'],['refund','原文 · 退款标准'],['warranty','原文 · 保修'],['other','原文 · 其他协议']])el(mode,'option',l).value=v
 vis.onchange=()=>{group.disabled=vis.value==='public';if(group.disabled)group.value=''}
 el(upload,'small','严格政策请按主题上传单份完整 TXT 或 Markdown。指定内部权限组后仅该组的内部人员可查阅。')
 btn(r,'上传解析' ,async()=>{
  if(!f.files[0])throw Error('请先选取资料')
  const fd=new FormData();fd.append('file',f.files[0])
  await api('/knowledge/upload?'+new URLSearchParams({model:model.value.trim().toUpperCase(),visibility:vis.value,topic:mode.value,answer_mode:mode.value?'extractive':'generative',access_group:group.value.trim(),version:version.value||'1'}),fd);await library()
 },'primary')
 const bar=row(feed),q=el(bar,'input');q.placeholder='输入检索测试问题'
 const result=el(feed,'div')
 btn(bar,'测试检索',async()=>{result.replaceChildren();for(const d of (await api('/search',{query:q.value})).results)el(result,'p',d.title+' / '+d.content)})
 for(const doc of await api('/knowledge/versions')){
  const t=tile();el(t,'b',doc.title+'  ·  v'+doc.version)
  el(t,'p',[doc.model,name(doc.visibility),doc.author?'提交人 '+doc.author:'',doc.access_group,doc.answer_mode==='extractive'?'原文直出':'生成式',name(doc.stage),doc.error].filter(Boolean).join(' / '))
  const r=row(t)
  btn(r,'分块预览',async b=>{
   for(const chunk of await api('/knowledge/'+doc.id+'/chunks')){
    el(t,'p','第 '+chunk.page+' 页 · '+chunk.content)
    if(chunk.image)el(t,'img').src='data:image/png;base64,'+chunk.image
   }
   b.remove()
  })
  const a={review:['publish','审核发布'],archived:['publish','回滚到此版'],published:['archive','归档'],failed:['retry','重新解析']}[doc.stage]
  if(a?.[0]==='publish'&&(doc.answer_mode==='extractive'||doc.access_group)&&doc.author===user.username){el(r,'small','等待另一位有权限的管理员复核');continue}
  if(a)btn(r,a[1],async()=>{await api('/knowledge/'+doc.id+'/'+a[0],{});await library()})
 }
}
async function metrics(){
 page('工具与追踪')
 const agg=await api('/monitor/issues')
 const summary=tile()
 el(summary,'b','最近 24 小时 · '+agg.total+' 个问题')
 const rate=n=>agg.total?(100*n/agg.total).toFixed(1)+'%':'暂无数据'
 el(summary,'p','用户确认自助解决 '+rate(agg.self_service)+' · 首轮解决 '+rate(agg.first_contact)+' · 升级 '+rate(agg.escalated)+' · 等待投递 '+agg.queued)
 const stats=await api('/feedback')
 for(const s of stats)el(feed,'p',s.topic+' · 收到 '+s.total+' 条评价，未解决 '+s.unsolved+' 条')
 const bar=row(feed),q=el(bar,'input');q.placeholder='粘贴请求编号'
 const log=el(feed,'pre')
 btn(bar,'查询链路',async()=>{log.textContent=JSON.stringify(await api('/traces/'+encodeURIComponent(q.value)),null,2)})
 for(const [key,v] of Object.entries(await api('/monitor'))){
  const t=tile();el(t,'b',key);el(t,'p',v.total+' 次调用 · 平均 '+v.avg_latency_ms.toFixed(1)+' ms · '+v.circuit_state)
 }
}
async function reviewCases(state='pending',offset=0){
 page('异常样本审核')
 const bar=row(feed)
 for(const [key,title] of Object.entries({pending:'待审核',approved:'已通过',rejected:'已忽略'})){
  btn(bar,title,()=>reviewCases(key)).disabled=key===state
 }
 btn(bar,'导出已通过的回归集',async()=>{
  const data=await api('/eval/cases/export')
  const link=document.createElement('a')
  link.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}))
  link.download='regressions-'+data.revision.slice(0,12)+'.json'
  link.click()
  setTimeout(()=>URL.revokeObjectURL(link.href),1000)
 })
 el(feed,'p','仅使用合成问句和演示订单。请核对预期工具、参数和答案，勿填写顾客原话、地址、姓名或凭证。导出的 JSON 放入 examples/regressions/ 后将随 CI 回放。')
 const result=await api('/eval/cases?state='+state+'&offset='+offset)
 if(!result.items.length)el(feed,'p','当前没有样本。')
 const reasons={negative:'负反馈',missing:'证据不足',recovered:'工具重试或恢复',partial:'部分失败',degraded:'服务降级',repeat_clarify:'重复澄清',unclear:'意图不明确',evidence:'缺少依据',feedback:'连续负反馈',failure:'连续失败',policy:'政策冲突',round_limit:'轮次超限'}
 for(const item of result.items){
  const d=tile()
  el(d,'b',(reasons[item.trigger_reason]||item.trigger_reason)+' · '+item.intent+' / '+item.outcome+' · 第 '+item.turn_no+' 轮')
  el(d,'p',new Date(item.created*1000).toLocaleString()+' · '+item.request_id)
  const log=el(d,'details')
  el(log,'summary','查看调用链')
  log.ontoggle=async()=>{
   if(log.open&&log.children.length===1)el(log,'pre',JSON.stringify((await api('/traces/'+item.request_id)).events,null,2))
  }
  if(state!=='pending'){
   el(d,'small','审核人 '+item.reviewer)
   if(item.scenario)el(d,'pre',JSON.stringify(JSON.parse(item.scenario),null,2))
   continue
  }
  const form=el(d,'details')
  el(form,'summary','标注复现步骤与预期结果')
  el(form,'p','context 按顺序填写前置问句，最后一轮按 calls 和 cards 核验。answer 中的短语必须全部出现。')
  const input=el(form,'textarea')
  input.rows=14
  input.style.width='100%'
  input.setAttribute('aria-label','脱敏回归样本 JSON')
  input.value=JSON.stringify({context:[],question:'',intent:item.intent,outcome:'answered',calls:[],answer:[''],forbidden:[],cards:{},evidence:{}},null,2)
  el(form,'small','工具示例 [{"name":"check_inventory","args":{"model":"K100"},"round":1}]，卡片示例 {"products.0.model":"K100"}，证据按切片 ID 填写原文短语。')
  const decide=async body=>{
   await api('/eval/cases/'+item.request_id,body)
   await reviewCases(state,offset)
  }
  btn(form,'审核通过并加入回归集',()=>decide({action:'approve',scenario:JSON.parse(input.value)}))
  btn(d,'忽略此样本',()=>decide({action:'reject'}))
 }
 const paging=row(feed)
 if(offset)btn(paging,'上一页',()=>reviewCases(state,offset-50))
 if(result.more)btn(paging,'下一页',()=>reviewCases(state,offset+50))
}
async function evaluation(){
 page('检索与客服评测')
 const reports=await api('/eval/results')
 el(feed,'p','以下为随项目保存的合成样例离线报告。数据集规模较小，不代表线上表现。')
 for(const [label,r] of Object.entries(reports)){
  const d=tile()
  el(d,'b',label+' · '+r.chat.total+' 条对话')
  const pct=n=>(n*100).toFixed(1)+'%'
  if(r.chat.pass_rate!=null)el(d,'p','任务通过 '+pct(r.chat.pass_rate)+' / 轨迹正确 '+pct(r.chat.trajectory_accuracy)+' / 证据引用匹配 '+pct(r.chat.citation_accuracy))
  if(r.chat.single_round!=null)el(d,'p','一轮处理 '+pct(r.chat.single_round)+'  /  大模型调用率 '+pct(r.chat.llm_rate))
  el(d,'p','意图命中 '+pct(r.chat.intent_accuracy)+'  /  工具集合匹配 '+pct(r.chat.tools_exact)+'  /  P95 '+r.chat.p95_ms+' ms')
  for(const [method,m] of Object.entries(r.retrieval)){
   el(d,'p',method+' · '+m.ranks.length+' 题 · Recall@3 '+pct(m.recall_at_3)+' · MRR@10 '+m.mrr_at_10.toFixed(4))
   if(m.negatives)el(d,'small','Precision@3 '+pct(m.precision_at_3)+' · NDCG@5 '+m.ndcg_at_5.toFixed(4)+' · 无匹配型号 '+m.negatives.length+' 题，正确返回空结果 '+pct(m.empty_accuracy))
  }
  el(d,'p','图片 '+r.image.method+' · '+r.image.rankings.length+' 张 · 首位命中 '+pct(r.image.recall_at_1))
  const details=el(d,'details')
  el(details,'summary','逐题查看')
  for(const x of r.chat.rows)el(details,'p',x.question+' → '+x.predicted+' / '+(x.failures?.length?'未通过 '+x.failures.join('、'):x.tools_match?'工具匹配':'工具偏差')+' / '+x.latency_ms+' ms')
 }
}

async function staffSearch(){
 page('内部资料检索')
 el(feed,'p','只显示你有权限访问的资料。内部规范仅供客服参考。')
 const r=row(feed),input=el(r,'input'),results=el(feed,'div')
 input.placeholder='输入关键词或商品型号'
 btn(r,'检索',async()=>{
  results.replaceChildren()
  const hits=(await api('/search',{query:input.value})).results
  if(!hits.length)el(results,'p','没有可用的资料。')
  for(const hit of hits){
   const d=tile(results)
   el(d,'b',hit.title+' · '+(hit.visibility==='internal'?'内部资料':'已授权资料')+' · v'+hit.version)
   el(d,'p',hit.content)
  }
 })
}

async function queues(){
 page('分派与异常恢复')
 btn($('top'),'刷新',queues)
 const q=await api('/ops/queues')
 el(feed,'h3','客服在办量')
 if(q.offline)el(feed,'p','商城暂不可用，已保留待投递工单。')
 else el(feed,'p','累计超时重排 '+q.expired+' 次 · 已核对退款 '+q.settled+' 笔')
 for(const x of q.load||[])el(feed,'p',x.handler+' · '+x.tasks+' 件')
 el(feed,'h3','待核对退款')
 for(const x of q.refunds||[]){
  const d=tile()
  el(d,'p',x.case_id+' · '+(x.state==='retry'?'等待重试':'等待人工核对')+' · '+x.attempts+' 次')
  btn(d,'核对详情',()=>detail(x.case_id))
 }
 if(!q.offline&&!q.refunds.length)el(feed,'p','暂无待核对退款')
 el(feed,'h3','人工工单投递')
 if(!q.transfers.length)el(feed,'p','暂无异常或待投递工单')
 for(const x of q.transfers){
  const d=tile()
  el(d,'p',x.id+' · '+({failed:'失败',queued:'排队中',blocked:'权限变更已阻止'}[x.state])+' · 尝试 '+x.attempts+' 次')
  if(x.state==='failed')btn(d,'使用原工单号重新投递',async()=>{await api('/ops/handoffs/'+x.id+'/retry',{});await queues()})
 }
}
