const $=id=>document.getElementById(id);
let tab,packet,report=null;
function say(s){$("status").textContent=s;}
async function getPacket(){
  const [active]=await chrome.tabs.query({active:true,currentWindow:true});
  if(!active?.url||!active.url.startsWith("https://"))throw Error("Open the exact approved HTTPS application form first.");
  const data=await chrome.runtime.sendNativeMessage("com.autoapply.assistant",{action:"packet",url:active.url});
  if(!data?.ok)throw Error(data?.error||"Native bridge returned no packet.");
  return [active,data];
}
function same(active,fresh){return active.id===tab.id&&fresh.application_id===packet.application_id&&fresh.url===packet.url;}
async function freshPacket(){const [active,fresh]=await getPacket();if(!same(active,fresh))throw Error("Active application changed. Reopen extension.");return [active,fresh];}
async function init(){
  try{
    [tab,packet]=await getPacket();
    say(packet.employer+" | "+packet.role+" | #"+packet.application_id+" | "+packet.platform);
    $("actions").hidden=false;
    for(const field of packet.fields){
      const p=document.createElement("p");p.textContent=field.label;
      const button=document.createElement("button");button.className="secondary";button.textContent="Copy approved answer";button.onclick=async()=>{
        try{const [,fresh]=await freshPacket();const item=fresh.fields.find(f=>f.id===field.id);if(!item)throw Error("Answer changed.");await navigator.clipboard.writeText(item.value);say("Approved answer copied.");}catch(e){say(e.message);}
      };p.append(button);$("answers").append(p);
    }
  }catch(e){say(e.message+" No application data was filled.");}
}
async function run(mode){
  $("fill").disabled=true;$("preview").disabled=true;$("report").disabled=true;$("saveReport").disabled=true;report=null;$("results").replaceChildren();
  try{
    const [active,fresh]=await freshPacket();
    const [r]=await chrome.scripting.executeScript({target:{tabId:active.id},func:fillApproved,args:[{url:fresh.url,role:fresh.role,fields:fresh.fields},mode]});
    if(r.result?.error)throw Error(r.result.error);
    const rows=r.result?.results||[];
    for(const row of rows){const p=document.createElement("p");p.textContent=row.status+" | "+row.label;$("results").append(p);}
    const unknown=r.result?.unknown||[];
    if(unknown.length){const p=document.createElement("p");p.textContent=unknown.length+" additional labelled controls detected; review manually."; $("results").append(p);}
    report={application_id:fresh.application_id,url:fresh.url,platform:fresh.platform,unmatched:rows.filter(x=>x.status.startsWith("manual")||x.status.startsWith("existing")),additional_fields:unknown};
    $("report").disabled=false;$("saveReport").disabled=false;
    say(mode==="preview"?"Preview only. No values changed.":"Autofill finished. Review each field; nothing submitted.");
  }catch(e){say(e.message);}
  finally{$("fill").disabled=false;$("preview").disabled=false;}
}
$("preview").onclick=()=>run("preview");$("fill").onclick=()=>run("fill");
$("copy").onclick=async()=>{try{const [,fresh]=await freshPacket();await navigator.clipboard.writeText(fresh.pdf_path);say("PDF path copied. Paste into file upload dialog.");}catch(e){say(e.message);}};
$("report").onclick=async()=>{if(!report)return;try{await navigator.clipboard.writeText(JSON.stringify(report,null,2));say("Question labels copied. Paste into your Job Application Guide chat for review.");}catch(e){say(e.message);}};
$("saveReport").onclick=async()=>{
  if(!report)return;
  $("saveReport").disabled=true;
  try{
    const [,fresh]=await freshPacket();
    const clean=(s,n)=>String(s||"").replace(/\s+/g," ").trim().slice(0,n);
    const meta={unmatched:report.unmatched.slice(0,100).map(x=>({id:x.id,status:clean(x.status,100)})),additional_fields:report.additional_fields.slice(0,100).map(x=>({labels:x.labels.slice(0,3).map(l=>clean(l,600)),type:x.type,required:x.required,choices:x.choices.slice(0,50).map(c=>clean(c,250))})),truncated:false};
    const message={action:"report",url:fresh.url,report:meta};
    while(new TextEncoder().encode(JSON.stringify(message)).length>3500){
      meta.truncated=true;
      if(meta.additional_fields.length)meta.additional_fields.pop();
      else if(meta.unmatched.length)meta.unmatched.pop();
      else throw Error("Report is too large.");
    }
    const r=await chrome.runtime.sendNativeMessage("com.autoapply.assistant",message);
    if(!r?.ok)throw Error(r?.error||"Report not saved.");
    say("Saved private field report for application #"+r.application_id+(r.truncated?" (partial). Copy the full report if needed.":". Ask ChatGPT to review it."));
  }catch(e){say(e.message);}finally{$("saveReport").disabled=false;}
};
init();
