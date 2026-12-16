const $=id=>document.getElementById(id);
const token=location.hash.slice(1);
let mode='random',active=false,persistent=false,connected=false,profiles={},seq=Date.now(),localOp=0,timer,applyTimer;
let actionQueue=Promise.resolve();
const fields=['minimum','maximum','hz','gate_ppm','high_percent'];
const config=()=>Object.fromEntries([['mode',mode],...fields.map(k=>[k,Number($(k).value)])]);
async function api(action,body={}){
 const r=await fetch('/api/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-Tuning-Token':token},body:JSON.stringify(body)});
 const result=await r.json();if(!r.ok)throw Error(result.error);return result;
}
function error(e){$('error').textContent=e.message||String(e);}
function renderState(s){
 connected=s.connected;
 if(!localOp||s.last_op>=localOp){persistent=!!s.persistent;active=s.active&&(persistent||s.last_op===localOp);}
 if(s.last_op>localOp)localOp=0;
 const live=connected&&s.ack_age_ms<10000,d=s.device;
 $('badge').textContent=connected?(s.active?(persistent?'已保存并使用 · 关页继续':active?'临时试听中':'其他页面正在试听'):d?.owned?'模式输出已关闭':'已连接 · 原模式'):'尚未连接设备';
 if(s.reconnecting)$('badge').textContent=s.active?'连接恢复中 · 当前模式等待恢复':s.pending_action?'已取消模式恢复 · 等待确认停止':'连接恢复中';
 $('status').textContent=s.error||(!connected?'先启动日常后台并等待 ready，再连接 Wi-Fi 设备；连接不会启动输出。':active?'移动滑块即时应用；检测到播放音频时输出。':'可先预览并保存参数，再点击启用。');
 $('applied').textContent=live?((d.applied/10).toFixed(1)+'%'):'—';
 $('audio').textContent=live?(d.audio?'有声音':'静音'):'—';
 $('carrier').textContent=live?(d.carrier_hz+' Hz'):'—';
 $('enable').disabled=!connected;$('use').disabled=!connected;$('restore').disabled=!(connected||s.reconnecting);$('off').disabled=!(connected||s.reconnecting);
 $('connect').disabled=connected||s.reconnecting;$('disconnect').disabled=!(connected||s.reconnecting);
 for(const k of fields)$(k).disabled=!!s.reconnecting||(mode==='fixed'&&(k==='maximum'||k==='hz'));
 seq=Math.max(seq,s.last_op||0);
}
function queueAction(action,use=persistent){
 clearTimeout(applyTimer);
 const c=config(),id=++seq;
 localOp=action==='apply'?id:0;
 actionQueue=actionQueue.catch(()=>{}).then(async()=>{
  if(action==='apply'&&id!==localOp)return;
  try{$('error').textContent='';renderState(await api(action,{seq:id,config:c,persistent:use}));}
  catch(e){active=false;error(e);}
 });
 return actionQueue;
}
function setConfig(c){mode=c.mode;for(const k of fields)$(k).value=c[k];renderParameters();}
function renderParameters(){
 const c=config();
 document.querySelectorAll('[data-mode]').forEach(b=>b.classList.toggle('selected',b.dataset.mode===mode));
 $('minimumValue').textContent=c.minimum+'%';$('maximumValue').textContent=c.maximum+'%';
 $('hzValue').textContent=c.hz.toFixed(1)+' Hz';$('high_percentValue').textContent=c.high_percent+'%';
 $('gate_ppmValue').textContent=(c.gate_ppm/10000).toFixed(2)+'% PCM';
 $('maximum').disabled=mode==='fixed';$('hz').disabled=mode==='fixed';$('pulseLabel').hidden=mode!=='pulse';
 $('frequencyNote').textContent=mode==='fixed'?'固定模式只使用最低占空比，频率不参与。':mode==='random'?'约每 '+Math.round(1000/c.hz)+' 毫秒随机选一个新占空比，期间保持。':'约每 '+(1/c.hz).toFixed(2)+' 秒完成一轮变化。';
 draw(c);
}
function changed(){
 renderParameters();
 if(active&&connected){clearTimeout(applyTimer);applyTimer=setTimeout(()=>queueAction('apply'),250);}
}
function draw(c){
 const canvas=$('curve'),ctx=canvas.getContext('2d'),w=canvas.width,h=canvas.height,p=35;
 ctx.clearRect(0,0,w,h);ctx.strokeStyle='#d5e1d6';ctx.fillStyle='#718477';ctx.font='12px sans-serif';
 for(const y of [0,20,40,60,80,100]){const py=h-p-y/100*(h-2*p);ctx.beginPath();ctx.moveTo(p,py);ctx.lineTo(w-p,py);ctx.stroke();ctx.fillText(y+'%',3,py+4);}
 const seconds=4;let random=1729,last=-1,rv=c.minimum;
 ctx.beginPath();ctx.strokeStyle='#2e7d58';ctx.lineWidth=2.5;
 for(let i=0;i<=650;i++){
  const t=i/650*seconds,phase=(t*c.hz)%1;let duty=c.minimum;
  if(mode==='random'){const step=Math.floor(t*c.hz);if(step!==last){random=(Math.imul(random,1664525)+1013904223)>>>0;rv=c.minimum+(c.maximum-c.minimum)*random/4294967296;last=step;}duty=rv;}
  if(mode==='smooth')duty=c.minimum+(c.maximum-c.minimum)*(.5-.5*Math.cos(2*Math.PI*phase));
  if(mode==='pulse')duty=phase<c.high_percent/100?c.maximum:c.minimum;
  const x=p+i/650*(w-2*p),y=h-p-duty/100*(h-2*p);i?ctx.lineTo(x,y):ctx.moveTo(x,y);
 }ctx.stroke();ctx.fillText('0 秒',p,h-9);ctx.fillText('4 秒',w-p-20,h-9);
 $('previewNote').textContent='有音频时的理论占空比曲线。随机预览仅示意，设备随机值会不同；实际形态取决于线圈、磁体、液体与温度。';
}
async function refreshPorts(){const r=await api('ports');$('port').replaceChildren(...r.ports.map(p=>new Option(p,p)));if(!r.ports.length)$('port').add(new Option('暂无已配对设备',''));}
function renderProfiles(){const old=$('profiles').value;$('profiles').replaceChildren(...Object.keys(profiles).map(n=>new Option(n,n)));$('profiles').value=old in profiles?old:Object.keys(profiles)[0]||'';}
fields.forEach(k=>$(k).oninput=()=>{if(k==='minimum'&&Number($('minimum').value)>Number($('maximum').value))$('maximum').value=$('minimum').value;if(k==='maximum'&&Number($('maximum').value)<Number($('minimum').value))$('minimum').value=$('maximum').value;changed();});
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>{mode=b.dataset.mode;changed();});
$('enable').onclick=()=>queueAction('apply',false);$('use').onclick=()=>queueAction('apply',true);$('off').onclick=()=>{active=false;queueAction('off');};$('restore').onclick=()=>{active=false;queueAction('restore');};
$('shutdown').onclick=async()=>{active=false;clearTimeout(applyTimer);await actionQueue.catch(()=>{});try{await api('shutdown');clearInterval(timer);$('badge').textContent='模式服务已退出';$('status').textContent='输出已停止。下次从 Windows 磁流体模式入口打开。';}catch(e){error(e);}};
$('refresh').onclick=()=>refreshPorts().catch(error);
$('connect').onclick=async()=>{try{renderState(await api('connect',{port:$('port').value}));$('error').textContent='';}catch(e){error(e);}};
$('disconnect').onclick=async()=>{active=false;clearTimeout(applyTimer);await actionQueue.catch(()=>{});try{renderState(await api('disconnect'));}catch(e){error(e);}};
$('save').onclick=async()=>{try{profiles=await api('save',{name:$('name').value,config:config()});renderProfiles();$('error').textContent='参数已保存在这台电脑。';}catch(e){error(e);}};
$('load').onclick=()=>{const c=profiles[$('profiles').value];if(c){if(active){active=false;queueAction('off');}setConfig(c);$('error').textContent='参数已载入，点击启用才会应用。';}};
$('requested').onclick=()=>{if(active){active=false;queueAction('off');}setConfig({mode:'random',minimum:20,maximum:100,hz:4,gate_ppm:1000,high_percent:40});$('error').textContent='已填入参数，尚未应用；请从低占空比逐步观察。';};
document.addEventListener('visibilitychange',()=>{if(document.hidden&&active&&!persistent){active=false;queueAction('off');}});
async function poll(){try{renderState(await api('state',{keepalive:active&&!document.hidden}));}catch(e){active=false;connected=false;error(e);$('badge').textContent='本机服务连接中断';$('applied').textContent='—';}}
renderParameters();renderState({connected:false,active:false});
Promise.all([refreshPorts(),api('profiles').then(p=>{profiles=p;renderProfiles();}),api('selected').then(setConfig),poll()]).catch(error);
timer=setInterval(poll,400);
