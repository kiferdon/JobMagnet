import assert from 'node:assert/strict';
import {writeFileSync} from 'node:fs';
const [port,url,workspace]=process.argv.slice(2);
const targets=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const target=targets.find(t=>t.type==='page');
const socket=new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve,reject)=>{socket.addEventListener('open',resolve,{once:true});socket.addEventListener('error',reject,{once:true});});
let serial=0;const pending=new Map();const errors=[];
socket.addEventListener('message',event=>{const message=JSON.parse(event.data);if(message.id){const callbacks=pending.get(message.id);pending.delete(message.id);if(message.error)callbacks.reject(new Error(JSON.stringify(message.error)));else callbacks.resolve(message.result);}else if(message.method==='Runtime.exceptionThrown')errors.push(message.params.exceptionDetails.text);});
function call(method,params={}){return new Promise((resolve,reject)=>{const id=++serial;pending.set(id,{resolve,reject});socket.send(JSON.stringify({id,method,params}));});}
async function evaluate(expression){const result=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});if(result.exceptionDetails)throw new Error(result.exceptionDetails.text);return result.result.value;}
async function until(expression,timeout=15000){const end=Date.now()+timeout;while(Date.now()<end){if(await evaluate(expression))return;await new Promise(r=>setTimeout(r,150));}throw new Error('Browser condition timed out: '+expression);}
async function screenshot(name){const result=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});writeFileSync(`${workspace}/${name}.png`,Buffer.from(result.data,'base64'));}
try{
  await call('Page.enable');await call('Runtime.enable');await call('Emulation.setDeviceMetricsOverride',{width:1450,height:1000,deviceScaleFactor:1,mobile:false});
  await call('Page.navigate',{url});
  await until("document.querySelectorAll('.vacancy').length===3");
  assert.equal(await evaluate('location.hash'),'');
  assert.equal(await evaluate('typeof window.pwned'),'undefined');
  assert.equal(await evaluate('document.cookie'),'');
  await until("document.getElementById('total').textContent==='4'");
  await evaluate("document.querySelector('.vacancy').click()");
  await until("document.querySelector('#detail pre')?.textContent.includes('Synthetic vacancy body')");
  assert.equal(await evaluate('typeof window.pwned'),'undefined');
  await until("document.querySelector('#detail a')?.href==='https://example.test/jobs/42'",3000);
  await evaluate("document.getElementById('close-detail').click();document.getElementById('category').value='rejected';document.getElementById('category').dispatchEvent(new Event('change'))");
  await until("document.querySelectorAll('.vacancy').length===1 && document.querySelector('.score').textContent==='0.88'");
  await evaluate("document.getElementById('category').value='';document.getElementById('category').dispatchEvent(new Event('change'))");
  await until("document.querySelectorAll('.vacancy').length===4");
  await evaluate("Promise.all([loadDetail('00000000-0000-0000-0000-000000000003'),loadDetail('00000000-0000-0000-0000-000000000003')])");
  assert.equal(await evaluate("document.querySelector('#detail h2').textContent"),'Detail revision 2','An old same-item response must not overwrite newer details');
  await evaluate("document.getElementById('close-detail').click()");
  await screenshot('dashboard-synthetic');
  await evaluate("document.querySelector('[data-view=terminal]').click()");
  await until("document.getElementById('console').textContent.includes('synthetic worker ready')");
  await screenshot('terminal-synthetic');
  await evaluate("document.getElementById('follow').click()");
  assert.equal(await evaluate("document.getElementById('follow').textContent"),'Resume follow');
  await evaluate("document.getElementById('clear').click()");
  assert.equal(await evaluate("document.getElementById('console').textContent"),'');
  await evaluate("document.getElementById('stop').click()");
  await until("document.getElementById('operation-title').textContent.includes('stop')");
  await call('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
  await screenshot('dashboard-mobile-synthetic');
  await call('Page.navigate',{url:url.replace('/#','/?view=terminal#')});
  await until("!document.getElementById('workspace').classList.contains('hidden')");
  assert.equal(await evaluate("document.getElementById('terminal-view').classList.contains('hidden')"),false,'Terminal launcher must open the live terminal directly');
  assert.deepEqual(errors,[]);
  console.log('Browser checks passed: fragment login, live updates, source-text safety, details/links, filtering, actual-console rendering, pause/clear, controls, desktop/mobile.');
}finally{socket.close();}
