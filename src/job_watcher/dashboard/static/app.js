"use strict";
const $ = id => document.getElementById(id);
const state = {page:0,snapshot:null,selected:null,detailVersion:null,publication:0,view:new URLSearchParams(location.search).get("view")==="terminal"?"terminal":"vacancies",follow:true,seen:new Set(),lines:[],labels:{},feed:null,feedBusy:false,statusBusy:false,logsBusy:false,authenticated:false};
const node = (tag,cls,text) => {const element=document.createElement(tag);if(cls)element.className=cls;if(text!==undefined)element.textContent=text;return element;};
const when = value => value ? new Date(value).toLocaleString([], {month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}) : "Unknown";
const sourceName = value => state.labels[value] || value;
const retrievalFamilies = ["network","access","extraction","render","other"];
const JEV_REASONS={jev_criteria:"Jev pre-filter: a profile requirement is not met",jev_low_score:"Jev pre-filter: fit below the cutoff",jev_not_vacancy:"Jev pre-filter: not a vacancy"};
const jevNote = item => item.state==="screened_out"&&String(item.processing_reason||"").startsWith("jev_")?(JEV_REASONS[item.processing_reason]||"Jev pre-filter skipped this vacancy"):null;
const retrievalBadge = item => {const r=item.retrieval;if(!r||item.state!=="pending")return null;if(r.phase==="ai_scoring")return "AI scoring";return {removed:"Removed",discovery:"Links"}[r.phase]||(r.cause==="scheduled_retry"?"Retry":r.cause==="pending"?"Fetching":r.phase==="retrieval"?"Retrieval":null);};
const retrievalSummary = item => [item.retrieval.label||item.retrieval.message,item.retrieval.retry_eligible&&item.retrieval.retry_after?"next retry "+when(item.retrieval.retry_after):null].filter(Boolean).join(" · ");
const workOptions = values => (values||[]).map(value=>({remote:"Remote",hybrid:"Hybrid",on_site:"On-site"}[value]||value)).join(" / ");
async function api(path, options={}) {
  const response=await fetch(path,{...options,headers:{"Content-Type":"application/json",...(options.headers||{})},cache:"no-store"});
  const data=await response.json();
  if(response.status===401){showLogin();throw new Error("Sign in locally to open the monitor.");}
  if(!response.ok)throw new Error(data.error||"Monitor unavailable");
  return data;
}
function showLogin() {state.authenticated=false;$("login").classList.remove("hidden");$("workspace").classList.add("hidden");}
function showWorkspace(){state.authenticated=true;$("login").classList.add("hidden");$("workspace").classList.remove("hidden");selectView(state.view);refreshAll();}
function notice(message){$("notice").textContent=message;$("notice").classList.toggle("hidden",!message);}
function connection(ok,text){const label=$("connection");label.replaceChildren(node("i","dot "+(ok?"green":"amber")),document.createTextNode(text));}
function filters(){const q={limit:50,page:state.page,sort:$("sort").value};for(const name of ["profile","source","category"]){if($(name).value)q[name]=$(name).value;}if($("search").value)q.q=$("search").value;if(state.page&&state.snapshot)q.snapshot=state.snapshot;return q;}
function options(select, values, label){const current=select.value;select.replaceChildren(node("option","",label));select.firstChild.value="";for(const value of values){const option=node("option","",value.name);option.value=value.id;select.append(option);}if([...select.options].some(o=>o.value===current))select.value=current;}
function resetFeed(){state.page=0;state.snapshot=null;loadFeed();}
async function loadFeed(){
  if(!state.authenticated||state.feedBusy)return;
  state.feedBusy=true;
  try{
    const data=await api("/api/feed?"+new URLSearchParams(filters()));state.feed=data;state.snapshot=data.snapshot;
    state.labels=data.sources||state.labels;
    const decisionOption=$("category").querySelector('option[value="chosen"],option[value="strong"]');if(decisionOption){decisionOption.value=data.match_thresholds?"chosen":"strong";decisionOption.textContent=data.match_thresholds?"Chosen":"Strong";}
    if(data.profiles)options($("profile"),data.profiles,"All profiles");
    const sources=Object.entries(state.labels).map(([id,name])=>({id,name}));
    if(sources.length)options($("source"),sources,"All sources");
    renderFeed(data);connection(true,"Live · refreshed now");
    if(state.selected){const card=data.items.find(i=>i.id===state.selected);if(card&&card.version!==state.detailVersion&&state.publication===0)loadDetail(state.selected);}
  }catch(error){connection(false,"Feed unavailable");notice(error.message);}
  finally{state.feedBusy=false;}
}
function renderFeed(data){
  $("total").textContent=data.total;$("nav-count").textContent=data.total;$("shown").textContent=data.items.length;
  $("potential").textContent=data.items.filter(i=>i.category==="potential"||i.state==="pending").length;
  $("blocked").textContent=data.items.filter(i=>i.blockers.length).length;
  const feed=$("feed"), scroll=feed.scrollTop;feed.replaceChildren();
  if(!data.items.length){const empty=node("div","empty");empty.append(node("strong","",data.total?"No items on this page":"No incoming vacancies in this view"),node("span","","The live feed will update automatically. All categories are shown unless you select a filter."));feed.append(empty);}
  for(const item of data.items){
    const row=node("article","vacancy"+(state.selected===item.id?" selected":""));row.dataset.id=item.id;row.tabIndex=0;
    const scoreBlock=node("div","score-block");
    const numeric=item.score===null?null:Number(item.score);
    scoreBlock.append(node("div","score "+(numeric===null?"pending":item.category==="chosen"||item.category==="strong"?"high":item.category==="potential"?"mid":"low"),numeric===null?((jevNote(item)?"Jev":null)||({failed:"Error",locally_filtered:"Filtered",screened_out:"Screened",waiting_content:"Waiting",content_unavailable:"No text"}[item.state]||retrievalBadge(item)||"Scoring")):numeric.toFixed(2)));
    if(numeric!==null){scoreBlock.append(node("small","",Math.round(Number(item.coverage)*100)+"% known"));const bar=node("progress");bar.max=1;bar.value=Number(item.coverage);bar.setAttribute("aria-label","Evidence coverage");scoreBlock.append(bar);if(item.weight!==null&&item.weight!==undefined)scoreBlock.append(node("small","",`${Number(item.raw_score).toFixed(2)} × weight ${item.weight}`));if(item.stale_profile)scoreBlock.append(node("small","stale","earlier profile version"));}
    const main=node("div","vacancy-main");main.append(node("h3","",item.role||"Unclassified source message"));if(item.company)main.append(node("p","company",item.company));main.append(node("p","preview",item.preview||"Original message available in details."));
    if(item.work_arrangements?.length)main.append(node("p","",workOptions(item.work_arrangements)));
    const metadata=node("div","vacancy-meta");for(const source of item.sources)metadata.append(node("span","source-chip",sourceName(source)));metadata.append(node("span","",when(item.received_at)));if(item.source_count>1)metadata.append(node("span","",item.source_count+" source publications"));main.append(metadata);
    const assessment=node("div","assessment"), category=item.state==="scored"?item.category:item.state;
    const labels={chosen:"Chosen",strong:"Strong",potential:"Potential",rejected:"Rejected",pending:"Scoring",failed:"Processing failed",locally_filtered:"Locally filtered",screened_out:"AI screened out",waiting_content:"Waiting for content",content_unavailable:"Content unavailable"};assessment.append(node("span","badge "+category,jevNote(item)?"Jev filtered":labels[category]||category));
    assessment.append(node("p","",item.blockers.length?item.blockers.length+" blocker(s) · review details":item.score_state==="insufficient"?"Insufficient information":item.unknown.length?item.unknown.length+" item(s) need checking":item.state==="scored"?"All assessed criteria clear":jevNote(item)||({locally_filtered:"Programmatic admission skipped this content",screened_out:"AI screening found no relevant vacancy",waiting_content:"Waiting for a readable job description",content_unavailable:"No readable job description could be retrieved"}[item.state]||"Waiting for evaluation")));
    if(item.partial_content)assessment.append(node("p","","Partial description · potential until reviewed"));
    if(item.retrieval&&item.retrieval.phase!=="complete"&&retrievalSummary(item))assessment.append(node("p","retrieval-note"+(retrievalFamilies.includes(item.retrieval.family)?" "+item.retrieval.family:""),retrievalSummary(item)));
    row.append(scoreBlock,main,assessment);row.addEventListener("click",()=>{state.publication=0;loadDetail(item.id);});row.addEventListener("keydown",event=>{if(event.key==="Enter"){state.publication=0;loadDetail(item.id);}});feed.append(row);
  }
  feed.scrollTop=scroll;$("page-label").textContent=data.total?`${state.page*50+1}–${state.page*50+data.items.length} of ${data.total} vacancies`:"Waiting for incoming vacancies";
  $("previous").disabled=state.page===0;$("next").disabled=!data.has_next;$("latest").classList.toggle("hidden",state.page===0);
}
async function loadDetail(ident){
  state.selected=ident;$("detail").classList.remove("hidden");
  const token=(state.detailSequence||0)+1;state.detailSequence=token;state.detailRequest=token;
  try{
    const item=await api("/api/item?"+new URLSearchParams({id:ident,publication:state.publication}));if(state.detailRequest!==token)return;
    state.detailVersion=item.version;const content=$("detail-content");content.replaceChildren(node("div","eyebrow",item.sources.map(sourceName).join(" · ")),node("h2","",item.role||"Original source message"));
    if(item.company)content.append(node("p","",item.company));
    if(item.work_arrangements?.length)content.append(node("p","",workOptions(item.work_arrangements)));
    if(item.partial_content)content.append(node("p","notice","Only a partial source description is available. Review the original post before acting."));
    if(item.retrieval){content.append(node("h3","","Description retrieval"),node("p","",item.retrieval.label||item.retrieval.message||item.retrieval.status));const retrieval=node("ul");
      for(const [label,value] of [["Cause",item.retrieval.cause],["Stage",item.retrieval.stage],["Code",item.retrieval.code],["Target",item.retrieval.target],["Connection attempts",item.retrieval.attempts],["Extractor version",item.retrieval.extractor_version],["Automatic retry",item.retrieval.retry_eligible?(item.retrieval.retry_after?when(item.retrieval.retry_after):"scheduled"):"not scheduled"],["Link discovery",item.retrieval.discovery?`${item.retrieval.discovery.status||"recorded"} · ${item.retrieval.discovery.links??0} link(s)${item.retrieval.discovery_stale?" · previous links kept":""}`:null],["Link binding",item.retrieval.binding],["AI scoring",item.retrieval.ai_scoring?"in progress":null],["Details",item.retrieval.message]]){if(value!==null&&value!==undefined&&value!=="")retrieval.append(node("li","",`${label}: ${value}`));}
      content.append(retrieval);}
    for(const result of item.evaluation?.profile_results||[]){content.append(node("h3","",result.profile_name),node("p","",`Fit ${result.score??"unscored"} · evidence ${Math.round(Number(result.coverage||0)*100)}% · ${result.category}`));
      if(result.explanation)content.append(node("p","",result.explanation));
      if(result.evidence?.length){const evidence=node("ul");for(const quote of result.evidence)evidence.append(node("li","",quote));content.append(node("h3","","Supporting evidence"),evidence);}
      for(const [label,entries] of [["Blockers",result.violated],["Needs checking",result.unknown],["Matches",result.satisfied]]){if(entries?.length){content.append(node("h3","",label));const list=node("ul");for(const text of entries)list.append(node("li","",text));content.append(list);}}
      if(result.breakdown?.length){content.append(node("h3","","Score breakdown"));const list=node("ul");for(const r of result.breakdown)list.append(node("li","",`${r.field.replaceAll("_"," ")}: ${r.outcome} · match ${r.match} · weight ${r.weight}`));content.append(list);}}
    content.append(node("h3","","Original message"));
    if(item.revisions?.length>1){const select=node("select");select.setAttribute("aria-label","Source revision");item.revisions.forEach((r,index)=>{const option=node("option","",`${sourceName(r.source_id)} · revision ${r.revision} · ${when(r.received_at)}`);option.value=index;select.append(option);});select.value=state.publication;select.addEventListener("change",()=>{state.publication=Number(select.value);loadDetail(ident);});content.append(select);}
    for(const publication of item.publications||[])content.append(node("pre","",publication.text||"No text"));
    const preview=item.display_preview||item.evaluation?.preview;if(preview){content.append(node("h3","","Source display metadata"),node("p","",`Source reference: ${preview.content_key} · SHA-256 ${preview.content_sha256}`));const fields=node("ul");for(const [label,value] of [["Role",preview.role],["Company",preview.company],...(preview.work_arrangements||[]).map(value=>["Work option",value])]){if(value)fields.append(node("li","",`${label}: ${label==="Work option"?workOptions([value.value]):value.value} · source characters ${value.start}–${value.end}`));}content.append(fields);}
    const facts=item.evaluation?.facts;if(facts){content.append(node("h3","","Extracted facts"));const grid=node("div","facts");for(const [name,value] of Object.entries(facts)){if(value===null||["evidence","extractor_version"].includes(name))continue;const field=node("div","fact");field.append(node("small","",name.replaceAll("_"," ")),node("span","",typeof value==="object"?JSON.stringify(value):String(value)));grid.append(field);}content.append(grid);}
    for(const url of new Set([...(item.source_links||[]),item.evaluation?.application_url,...(item.evaluation?.publication_urls||[])])){if(!url)continue;try{const parsed=new URL(url);if(!["https:","http:"].includes(parsed.protocol))continue;const link=node("a","",url);link.href=url;link.target="_blank";link.rel="noopener noreferrer";const paragraph=node("p");paragraph.append(link);content.append(paragraph);}catch{}}
  }catch(error){$("detail-content").replaceChildren(node("p","error",error.message));}
}
async function loadStatus(){
  if(!state.authenticated||state.statusBusy)return;state.statusBusy=true;
  try{const data=await api("/api/status");const group=$("service-status");group.replaceChildren();let issues=[];let running=false;
    for(const service of data.services||[]){const up=service.state==="running";if(up&&service.service==="matcher")running=true;const pill=node("div","service-pill");const problem=service.poller?.last_error_code||service.send_blocked_code||service.status_error||service.codex?.last_error_code;const color=!up?"red":problem?"amber":"green";pill.append(node("i","dot "+color),node("span","",service.service),node("small","",problem||service.health||service.state));group.append(pill);if(problem)issues.push(service.service+": "+problem);
      if(service.service==="telegram-reader"){const box=$("sources");box.replaceChildren();for(const source of service.sources||[]){const row=node("div","source-item");row.append(node("i","dot "+(source.last_error_code?"amber":source.initialized?"green":"amber")),node("span","",sourceName(source.source_id)));row.title=source.last_error_code||"Last successful scan: "+when(source.last_success_at);box.append(row);if(source.last_error_code)issues.push(source.source_id+": "+source.last_error_code);}}}
    const op=data.operation;if(op){$("operation-panel").classList.remove("hidden");$("operation-title").textContent=op.action+" · "+op.state;$("operation-output").textContent=op.output||"Waiting for process output…";}
    const busy=op?.state==="running";for(const id of ["start","stop","restart"])$(id).disabled=busy;
    if(!running)notice("Monitoring is stopped or starting. Use Start monitoring; stored data is preserved.");else if(issues.length)notice(issues.join(" · "));else notice("");
  }catch(error){notice(error.message);}finally{state.statusBusy=false;}
}
async function loadLogs(){
  if(!state.authenticated||!state.follow||state.logsBusy)return;state.logsBusy=true;
  try{const data=await api("/api/logs?"+new URLSearchParams({services:$("log-service").value,tail:150}));for(const line of data.text.split("\n")){if(!line||state.seen.has(line))continue;state.seen.add(line);state.lines.push(line);}state.lines=state.lines.slice(-500);if(state.seen.size>5000)state.seen=new Set(state.lines);$("console").textContent=state.lines.join("\n")||"No service output yet. This view follows actual stdout and stderr.";$("console").scrollTop=$("console").scrollHeight;$("terminal-state").textContent="● Following live output";$("log-updated").textContent="Updated "+when(data.checked_at);
  }catch(error){$("terminal-state").textContent=error.message;}finally{state.logsBusy=false;}
}
async function control(action){try{const data=await api("/api/control",{method:"POST",body:JSON.stringify({action})});notice(action+" · "+data.state);selectView("terminal");loadStatus();}catch(error){notice(error.message);}}
function selectView(view){state.view=view;$("vacancies-view").classList.toggle("hidden",view!=="vacancies");$("terminal-view").classList.toggle("hidden",view!=="terminal");$("quality-view").classList.toggle("hidden",view!=="quality");$("view-label").textContent=view==="terminal"?"Live terminal":view==="quality"?"Source quality":"Vacancies";for(const button of document.querySelectorAll("[data-view]"))button.classList.toggle("active",button.dataset.view===view);if(view==="terminal")loadLogs();if(view==="quality")loadQuality(true);}
function refreshAll(){loadFeed();loadStatus();if(state.view==="quality")loadQuality();if(state.view==="terminal")loadLogs();}
$("login-form").addEventListener("submit",async event=>{event.preventDefault();try{await api("/api/session",{method:"POST",body:JSON.stringify({key:$("access-key").value})});$("access-key").value="";showWorkspace();}catch(error){$("login-error").textContent=error.message;}});
for(const element of document.querySelectorAll("[data-view]"))element.addEventListener("click",()=>selectView(element.dataset.view));
for(const name of ["profile","source","category","sort"])$(name).addEventListener("change",resetFeed);
let searchTimer;$("search").addEventListener("input",()=>{clearTimeout(searchTimer);searchTimer=setTimeout(resetFeed,250);});
$("refresh-quality").addEventListener("click",()=>loadQuality(true));
$("refresh").addEventListener("click",refreshAll);$("previous").addEventListener("click",()=>{state.page--;loadFeed();});$("next").addEventListener("click",()=>{state.page++;loadFeed();});$("latest").addEventListener("click",resetFeed);
$("close-detail").addEventListener("click",()=>{state.selected=null;state.detailRequest=null;$("detail").classList.add("hidden");});
for(const action of ["start","stop","restart"])$(action).addEventListener("click",()=>control(action));
$("follow").addEventListener("click",()=>{state.follow=!state.follow;$("follow").textContent=state.follow?"Pause follow":"Resume follow";$("terminal-state").textContent=state.follow?"Following live output":"Paused · services continue running";if(state.follow)loadLogs();});
$("clear").addEventListener("click",()=>{state.lines=[];$("console").textContent="";});$("log-service").addEventListener("change",()=>{state.lines=[];state.seen.clear();loadLogs();});
async function initialize(){const fragment=new URLSearchParams(location.hash.slice(1));let key=fragment.get("key");if(key){history.replaceState(null,"",location.pathname+location.search);try{await api("/api/session",{method:"POST",body:JSON.stringify({key})});key=null;showWorkspace();return;}catch(error){$("login-error").textContent=error.message;}}try{await api("/api/status");showWorkspace();}catch{showLogin();}}
initialize();setInterval(refreshAll,2000);

async function loadQuality(force=false){
  if(!state.authenticated||state.qualityBusy||(!force&&Date.now()-(state.qualityAt||0)<30000))return;
  state.qualityBusy=true;
  try{const data=await api("/api/source-stats");const rows=$("quality-rows");rows.replaceChildren();
    for(const source of data.sources||[]){const row=node("tr");for(const value of [source.rank?`${source.rank}. ${source.label}`:`${source.label} · collecting sample`,source.raw_posts??source.received,source.unique_jobs??source.received,source.settled,source.useful,source.useful_yield===null?"—":Math.round(source.useful_yield*100)+"%",(source.partial_content||0)+(source.waiting_content||0)+(source.pending||0)+(source.triage_pending||0)+(source.triage_uncertain||0),source.estimated_tokens===null?"Unknown":Math.round(source.estimated_tokens)])row.append(node("td","",value));
      for(const issue of source.issues||[]){const entry=node("div","retrieval-note",issue.code.replaceAll("_"," "));if(issue.source_url){try{const url=new URL(issue.source_url);if(["http:","https:"].includes(url.protocol)){const link=node("a","","Open post");link.href=url.href;link.target="_blank";link.rel="noopener noreferrer";entry.append(document.createTextNode(" · "),link);}}catch{}}row.firstChild.append(entry);}rows.append(row);}
    $("quality-note").textContent="Matching and structural triage tokens are shared-cost estimates. Unknown usage stays unknown. Source rankings use retained records and exclude incomplete assessments. No source is removed automatically.";state.qualityAt=Date.now();
  }catch(error){$("quality-note").textContent=error.message;}finally{state.qualityBusy=false;}
}
