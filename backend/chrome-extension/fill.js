/* Adaptive, explicit, single-page autofill. No clicks or submission. */
function fillApproved(packet, mode) {
  "use strict";
  mode=mode||"fill";
  const norm=s=>(s||"").normalize("NFKC").replace(/\s+/g," ").replace(/\s*\*\s*$/,"").trim().toLowerCase();
  if(location.protocol!=="https:"||location.href!==packet.url) return {error:"Exact approved URL changed. Nothing filled."};
  const role=norm(packet.role);
  const visible=e=>e.getClientRects().length>0&&getComputedStyle(e).visibility!=="hidden";
  const heading=[...document.querySelectorAll("h1,h2,h3,[role=heading]")].some(e=>{
    const t=norm(e.textContent);return visible(e)&&[role,"apply for "+role,"apply to "+role,"application for "+role].includes(t);
  });
  // Pinpoint application pages use "Apply" as the heading and link back to the vacancy.
  // Require the exact approved posting path, visible exact-role backlink and exact branded title.
  const pinpoint=packet.platform==="pinpoint"&&location.hostname.endsWith(".pinpointhq.com")&&
    /^\/(?:[a-z]{2}\/)?postings\/[0-9a-f-]{36}\/applications\/new$/.test(location.pathname);
  const employer=norm(packet.employer);
  const pinIdentity=pinpoint&&role&&employer&&
    norm(document.title)===norm("New Application | "+packet.role+" | "+packet.employer+" Careers")&&
    [...document.querySelectorAll("a.external-panel__back-link[href]")].filter(e=>
      visible(e)&&norm(e.textContent)===role&&
      e.href===location.origin+location.pathname.replace(/\/applications\/new$/,"")
    ).length===1;
  if(!role||(pinpoint?!pinIdentity:!heading))return {error:"Exact role identity not found. Nothing filled. Recheck the application in ChatGPT."};
  const allowed=new Set(["text","email","tel","url","number","textarea","select-one"]);
  const typeOf=e=>e.tagName==="TEXTAREA"?"textarea":e.tagName==="SELECT"?"select-one":e.type;
  const controls=[...document.querySelectorAll("input,textarea,select")].filter(e=>allowed.has(typeOf(e))&&!e.disabled&&!e.readOnly&&visible(e)&&!e.closest("[inert],[aria-hidden=true]")&&!/password|one-time-code|credit-card|cc-|current-password|new-password/i.test(e.autocomplete||""));
  const aliases={
    first_name:["first name","given name","forename"],
    last_name:["last name","surname","family name"],
    full_name:["name","full name","candidate name","applicant name"],
    email:["email","email address","e-mail","e-mail address"],
    phone:["phone","phone number","telephone","telephone number","mobile","mobile number"],
    linkedin:["linkedin","linkedin profile","linkedin url","linkedin profile url"],
    github:["github","github profile","github url","github profile url"]
  };
  function labelInfo(el){
    const labels=[el.getAttribute("aria-label"),...Array.from(el.labels||[],l=>l.textContent)];
    for(const id of (el.getAttribute("aria-labelledby")||"").split(/\s+/).filter(Boolean))labels.push(document.getElementById(id)?.textContent);
    if(pinIdentity&&el.form){
      const nativeNames={address1:"Address line 1",address2:"Address line 2",town:"Town or city",postcode:"Postcode"};
      const m=/^application_form\[application\]\[(address1|address2|town|postcode)\]$/.exec(el.name);
      if(m)return [norm(nativeNames[m[1]])];
    }
    const direct=[...new Set(labels.map(norm).filter(Boolean))];
    if(direct.length)return direct;
    let p=el.parentElement;
    for(let n=0;p&&n<4;n++,p=p.parentElement){
      if(p.querySelectorAll("input:not([type=hidden]):not([type=checkbox]):not([type=radio]),textarea,select").length!==1)break;
      const names=[...p.querySelectorAll("label,legend,[role=label]")].filter(e=>!e.contains(el)).map(e=>norm(e.textContent)).filter(Boolean);
      if(names.length)return [...new Set(names)];
      const siblings=[...p.children].filter(e=>!e.contains(el)&&!e.querySelector("input,textarea,select,button")&&visible(e)).map(e=>norm(e.textContent)).filter(t=>t&&t.length<=600);
      if(siblings.length===1)return siblings;
    }
    return [];
  }
  const labels=new Map(controls.map(e=>[e,labelInfo(e)]));
  function compatible(f,e){
    const t=typeOf(e);
    if(pinIdentity&&t!=="select-one"&&(e.getAttribute("role")==="combobox"||e.getAttribute("aria-autocomplete")==="list"))return false;
    if(t==="select-one")return ["select","select-one","combobox","yes-no","radio","text"].includes(f.type);
    if(["select","select-one","combobox","yes-no","radio"].includes(f.type))return false;
    if(f.type==="textarea")return t==="textarea";
    if(t==="textarea")return f.type==="text";
    if(t==="number")return f.type==="number"&&/^\d+(?:\.\d+)?$/.test(f.value);
    if(t==="email")return f.type==="email"||f.category==="email";
    if(t==="tel")return f.type==="tel"||f.category==="phone";
    if(t==="url")return f.type==="url"||["linkedin","github"].includes(f.category);
    return ["text","email","url","tel","number"].includes(f.type);
  }
  const matches=new Map();
  for(const f of packet.fields){
    const wanted=norm(f.label);
    if(!wanted)continue;
    const exact=controls.filter(e=>compatible(f,e)&&labels.get(e).includes(wanted));
    let candidates=exact;
    if(!exact.length&&aliases[f.category]?.includes(wanted)){
      candidates=controls.filter(e=>compatible(f,e)&&labels.get(e).some(l=>aliases[f.category].includes(l)));
    }
    if(candidates.length===1)matches.set(f,candidates[0]);
  }
  const collisions=new Map();
  for(const e of matches.values())collisions.set(e,(collisions.get(e)||0)+1);
  function fillPinpointRadio(f){
    if(!pinIdentity||f.type!=="radio"||!["yes","no"].includes(norm(f.value)))return null;
    const groups=new Map();
    for(const e of document.querySelectorAll('input[type=radio][name]')){
      if(!e.form||e.disabled||!visible(e))continue;
      if(!/^application_form\[application\]\[answers_attributes\]\[\d+\]\[boolean_answer\]$/.test(e.name))continue;
      const key=e.name.replace(/\[/g,"_").replace(/\]/g,"");
      const labels=[...e.form.querySelectorAll("label.external-form__label")].filter(l=>l.htmlFor===key&&visible(l));
      if(labels.length!==1||norm(labels[0].querySelector(".external-form__label--title")?.innerText)!==norm(f.label))continue;
      if(!groups.has(e.name))groups.set(e.name,[]);
      groups.get(e.name).push(e);
    }
    if(groups.size!==1)return "manual: radio question unmatched or ambiguous";
    const radios=[...groups.values()][0];
    const choices=radios.map(e=>norm([...e.labels].map(l=>l.innerText).join(" ")));
    if(radios.length!==2||choices.slice().sort().join("|")!=="no|yes")return "manual: radio choices ambiguous";
    const target=radios[choices.indexOf(norm(f.value))];
    if(target.checked)return "already matches";
    if(radios.some(e=>e.checked))return "existing choice: unchanged";
    if(mode==="preview")return "ready: radio";
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"checked").set.call(target,true);
    target.dispatchEvent(new Event("input",{bubbles:true}));
    target.dispatchEvent(new Event("change",{bubbles:true}));
    return target.checked?"filled: review":"manual: not accepted";
  }
  const results=[],matched=new Set();
  for(const f of packet.fields){
    const el=matches.get(f);let status;
    const radio=fillPinpointRadio(f);
    if(radio!==null)status=radio;
    else if(!el||collisions.get(el)!==1)status="manual: unmatched or ambiguous";
    else if(!el.isConnected||!visible(el))status="manual: form changed";
    else {
      matched.add(el);
      if(el.tagName==="SELECT"){
        const options=[...el.options].filter(o=>!o.disabled&&(norm(o.textContent)===norm(f.value)||norm(o.value)===norm(f.value)));
        if(options.length!==1)status="manual: choice not uniquely matched";
        else if(el.value===options[0].value)status="already matches";
        else if(el.value&&norm(el.selectedOptions[0]?.textContent)&&!/^select(?: an?| your)?(?: option)?(?:\.\.\.)?$/.test(norm(el.selectedOptions[0]?.textContent)))status="existing choice: unchanged";
        else if(mode==="preview")status="ready: select";
        else {
          Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,"value").set.call(el,options[0].value);
          el.dispatchEvent(new Event("input",{bubbles:true}));el.dispatchEvent(new Event("change",{bubbles:true}));
          status=el.value===options[0].value?"filled: review":"manual: not accepted";
        }
      }else if(el.value===f.value)status="already matches";
      else if(el.value)status="existing value: unchanged";
      else if(mode==="preview")status="ready: fill";
      else {
        const proto=el.tagName==="TEXTAREA"?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
        const setter=Object.getOwnPropertyDescriptor(proto,"value")?.set;
        if(!setter)status="manual: unsupported control";
        else {
          setter.call(el,f.value);
          el.dispatchEvent(new Event("input",{bubbles:true}));el.dispatchEvent(new Event("change",{bubbles:true}));
          status=el.value===f.value?"filled: review":"manual: not accepted";
        }
      }
    }
    results.push({id:f.id||"",label:f.label,status});
  }
  // Labels only, never the current values of unknown fields.
  const unknown=controls.filter(e=>!matched.has(e)).map(e=>({labels:labels.get(e).slice(0,3),type:typeOf(e),required:!!e.required||e.getAttribute("aria-required")==="true",choices:e.tagName==="SELECT"?[...e.options].filter(o=>!o.disabled).slice(0,50).map(o=>o.textContent.trim()):[] })).filter(f=>f.labels.length).slice(0,100);
  return {results,unknown};
}
