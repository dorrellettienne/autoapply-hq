/* Read and edit only the exact verified native Pinpoint application form.
   No submission, navigation, arbitrary selectors or hidden-input mutation. */
async function reviewControls(action, expected, edits) {
  "use strict";
  const norm=s=>(s||"").replace(/\s+/g," ").trim();
  const visible=e=>!!e.getClientRects().length&&getComputedStyle(e).visibility!=="hidden";
  const forms=[...document.forms].filter(f=>visible(f)&&f.method.toLowerCase()==="post"&&
    f.action===location.origin+location.pathname.replace(/\/new$/,""));
  if(forms.length!==1)return {error:"Native form identity changed"};
  const form=forms[0], fields=[], targets=new Map(), manual=[];
  const known={first_name:"First name",last_name:"Last name",preferred_name:"Preferred name",
    email:"Email address",phone:"Phone",linkedin_url:"LinkedIn URL",address1:"Address line 1",
    address2:"Address line 2",town:"Town or city",postcode:"Postcode",cv:"Resume/CV",
    "date_of_birth(3i)":"Date of birth – day","date_of_birth(2i)":"Date of birth – month",
    "date_of_birth(1i)":"Date of birth – year"};
  const label=e=>norm([...e.labels||[]].map(l=>l.innerText).join(" ")||e.getAttribute("aria-label"));
  const choices=e=>[...e.options].filter(o=>!o.disabled&&o.value&&o.value!=="blank")
    .map(o=>({label:norm(o.textContent),value:o.value}));
  const add=(f,el,options=[])=>{
    if(targets.has(f.key))throw Error("Duplicate control identity");
    fields.push(f);targets.set(f.key,{el,options});
  };
  const elements=[...form.elements].filter(e=>!e.disabled&&visible(e));
  const radios=new Map();
  for(const e of elements){
    if(e.type==="radio"&&/^application_form\[application\]\[answers_attributes\]\[\d+\]\[boolean_answer\]$/.test(e.name)){
      if(!radios.has(e.name))radios.set(e.name,[]);
      radios.get(e.name).push(e);continue;
    }
    if(e.type==="hidden"||["button","submit","reset","image"].includes(e.type)||e.readOnly)continue;
    if(e.matches("input.react-select__input[role=combobox]")){
      const q=label(e), m=/^application_form_application_answers_attributes_(\d+)_text_answer$/.exec(e.id);
      const box=e.closest(".react-select__control");
      const select=m?form.querySelector('select[id="application_form_application_answers_attributes_'+m[1]+'_mobile_select"]'):null;
      const multi=!!box?.querySelector(".react-select__value-container--is-multi");
      const opts=select?choices(select):[];
      if(q&&m&&box&&!multi&&opts.length&&new Set(opts.map(o=>o.label)).size===opts.length){
        add({key:"widget:"+e.id,label:q,type:"widget",required:null,
          value:norm(box.querySelector(".react-select__single-value")?.innerText),choices:opts.map(o=>o.label)},e,opts);
      }else if(q)manual.push({label:q,reason:"Custom or multi-select control; review personally"});
      continue;
    }
    const m=/^application_form\[application\]\[([a-z0-9_()]+)\]$/.exec(e.name);
    const title=m&&known[m[1]];
    if(e.type==="file"&&title==="Resume/CV"){
      const file=e.files.length===1?e.files[0]:null;
      let sha=null;
      if(file&&file.size<=10485760){
        const digest=await crypto.subtle.digest("SHA-256",await file.arrayBuffer());
        sha=[...new Uint8Array(digest)].map(x=>x.toString(16).padStart(2,"0")).join("");
      }
      fields.push({key:"file:"+e.name,label:title,type:"file",required:true,value:file?.name||"",sha256:sha,choices:[]});
      continue;
    }
    if(e.type==="checkbox"&&e.name==="application[process_information]"&&label(e)){
      add({key:"native:"+e.name,label:label(e),type:"checkbox",required:!!e.required,
        value:e.checked?"Yes":"No",choices:["Yes","No"]},e);continue;
    }
    if(title&&["text","email","tel","url","select-one","date"].includes(e.type)){
      const opts=e.tagName==="SELECT"?choices(e):[];
      if(opts.length&&new Set(opts.map(o=>o.label)).size!==opts.length){
        manual.push({label:title,reason:"Ambiguous choices"});continue;
      }
      add({key:"native:"+e.name,label:title,type:opts.length?"select":e.type,
        required:!!e.required,value:opts.length?(opts.find(o=>o.value===e.value)?.label||""):e.value,
        choices:opts.map(o=>o.label)},e,opts);continue;
    }
    const q=label(e);
    if(q)manual.push({label:q,reason:"Unsupported control; review personally"});
  }
  for(const [name,rs] of radios){
    const target=name.replace(/\[/g,"_").replace(/\]/g,"");
    const labels=[...form.querySelectorAll("label.external-form__label")].filter(l=>l.htmlFor===target&&visible(l));
    const title=labels.length===1?labels[0].querySelector(".external-form__label--title"):null;
    const opts=rs.map(e=>({label:label(e),value:e.value,el:e}));
    if(!title||rs.length!==2||opts.map(o=>o.label).sort().join("|")!=="No|Yes"){
      manual.push({label:"Unmapped radio group",reason:"Question or options ambiguous"});continue;
    }
    add({key:"radio:"+name,label:norm(title.innerText),type:"radio",
      required:title.classList.contains("external-form__label--required")||rs.some(e=>e.required),
      value:opts.find(o=>o.el.checked)?.label||"",choices:["Yes","No"]},rs[0],opts);
  }
  const snapshot={fields,manual};
  if(action==="capture")return snapshot;
  if(action!=="edit"||JSON.stringify(snapshot)!==JSON.stringify(expected))
    return {error:"Live form changed; refresh review"};
  if(!Array.isArray(edits)||!edits.length||edits.length>50||new Set(edits.map(e=>e.key)).size!==edits.length)
    return {error:"Invalid edits"};
  const plan=[];
  for(const edit of edits){
    const f=fields.find(f=>f.key===edit.key), t=targets.get(edit.key);
    if(!f||!t||typeof edit.value!=="string"||edit.value.length>500||
      (f.choices.length&&!f.choices.includes(edit.value)))return {error:"Unverified field or choice"};
    if(f.type==="widget")return {error:"Widget changes require verified option interaction"};
    plan.push({f,t,value:edit.value});
  }
  const results=[];
  for(const {f,t,value} of plan){
    if(!t.el.isConnected||!visible(t.el)||t.el.form!==form)return {error:"Control changed",results};
    let el=t.el, prop="value", v=value;
    if(f.type==="radio"){el=t.options.find(o=>o.label===value).el;prop="checked";v=true;}
    else if(f.type==="checkbox"){prop="checked";v=value==="Yes";}
    else if(f.type==="select")v=t.options.find(o=>o.label===value).value;
    const proto=el.tagName==="SELECT"?HTMLSelectElement.prototype:HTMLInputElement.prototype;
    const setter=Object.getOwnPropertyDescriptor(proto,prop)?.set;
    if(!setter)return {error:"Unsupported setter",results};
    setter.call(el,v);
    el.dispatchEvent(new Event("input",{bubbles:true}));
    el.dispatchEvent(new Event("change",{bubbles:true}));
    results.push({key:f.key,accepted:el[prop]===v});
    if(el[prop]!==v)return {error:"Value not accepted",results};
  }
  return {results};
}
