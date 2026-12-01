/* Hub-owned UI only. Device names, file contents and terminal output are data. */
(() => {
'use strict';
const messages=__HUB_LANGUAGE_CATALOG__,languages=[['ru','🇷🇺','RU','Русский','Russian'],['en','🇬🇧','EN','English','English'],['ar','🇸🇦','AR','العربية','Arabic']];
const cookie=document.cookie.split(';').map(v=>v.trim()).find(v=>v.startsWith('owrt_hub_language='));
const language=languages.some(v=>v[0]===cookie?.slice(18))?cookie.slice(18):'ru',column=language==='ar'?1:0;
document.documentElement.lang=language;document.documentElement.dir=language==='ar'?'rtl':'ltr';document.documentElement.dataset.hubLanguage=language;
const escape=value=>Array.from(value,char=>'.*+?^${}()|[]'.includes(char)||char.charCodeAt(0)===92?String.fromCharCode(92)+char:char).join('');
const patterns=Object.entries(messages).filter(([key])=>/\{\d+\}/.test(key)).sort((a,b)=>b[0].length-a[0].length).map(([key,translations])=>{
 const slots=[],numeric=key.startsWith('{0} из ')||/^\{0\} (?:[КМГТП]и?Б|Б|роутер|сек|мин|ч |д )/.test(key)||key.startsWith('Команда {');let cursor=0,pattern='';for(const match of key.matchAll(/\{(\d+)\}/g)){pattern+=escape(key.slice(cursor,match.index))+(numeric?'([0-9٠-٩۰-۹.,% +−–-]+)':'([\\s\\S]*?)');slots.push(Number(match[1]));cursor=match.index+match[0].length;}
 return {expression:new RegExp('^'+pattern+escape(key.slice(cursor))+'$'),slots,value:translations[column]};
});
function translate(value,depth=0){
 if(language==='ru'||typeof value!=='string')return value;
 if(value.includes('\n')&&depth<3)return value.split('\n').map(line=>translate(line,depth+1)).join('\n');
 const key=value.trim().replace(/\s+/g,' ');if(!key)return value;
 let result=messages[key]?.[column];
 if(result===undefined&&key.endsWith(':')&&messages[key.slice(0,-1)])result=messages[key.slice(0,-1)][column]+':';
 if(result===undefined){const edges=key.match(/^([·•:—–>→←\s-]*)(.*?)([·•:—–>→←\s-]*)$/);if(edges&&messages[edges[2]])result=edges[1]+messages[edges[2]][column]+edges[3];}
 if(result===undefined&&depth<3){const system=key.match(/^(\[[A-Za-z]+Error \d+\]\s+)(.*)$/);if(system&&messages[system[2]])result=system[1]+messages[system[2]][column];}
 if(result===undefined&&depth<3){const numbered=key.match(/^(\d+\.\s+)([\s\S]+)$/);if(numbered){const translated=translate(numbered[2],depth+1);if(translated!==numbered[2])result=numbered[1]+translated;}}
 if(result===undefined){for(const item of patterns){const match=key.match(item.expression);if(match){result=item.value.replace(/\{(\d+)\}/g,(_,number)=>match[item.slots.indexOf(Number(number))+1]??'');break;}}}
 if(result===undefined&&depth<3){for(const separator of [': ',' — ',' · ']){const index=key.indexOf(separator);if(index>0){const prefix=key.slice(0,index),translated=messages[prefix]?.[column]||messages[prefix+':']?.[column];if(translated){result=translated.replace(/:$/,'')+separator+translate(key.slice(index+separator.length),depth+1);break;}}}}
 return result===undefined?value:value.slice(0,value.length-value.trimStart().length)+result+value.slice(value.trimEnd().length);
}
window.HubLanguage={language,translate,locale:language==='ar'?'ar':language==='en'?'en-GB':'ru-RU'};
const protectedSelector='script,style,code,pre,textarea,[contenteditable],.xterm,.terminal,#terminal,#sshTerminal,#vpsTerminal,.noteBody,.noteImages,.notesPreview span,.routerNameGradient,.name,[data-hub-username],.hubAvatar,.routerGroupChoice:not([data-router-group-choice=""]),#routerName,.routerGroupName,.hubNetworkRouterName,.fm-router-label,.fm-header .device,#fm-device-name,#fm-device-id,.fm-tree .mono,#fm-tree-paths button,.fm-table .filename,.fm-table .mono,.fm-dialogpath,.fm-codearea,.fm-editorhead .mono,.hub-language,[data-no-i18n],[translate="no"]';
function process(root){
 if(language==='ru'||root.nodeType===1&&root.closest(protectedSelector))return;
 const text=node=>{if(!node.parentElement||node.parentElement.closest(protectedSelector))return;const result=translate(node.nodeValue);if(result!==node.nodeValue)node.nodeValue=result;};
 if(root.nodeType===3){text(root);return;}
 if(root.nodeType!==1&&root!==document)return;
 const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);while(walker.nextNode())text(walker.currentNode);
 const elements=root.nodeType===1?[root,...root.querySelectorAll('[title],[placeholder],[aria-label],input[type=submit]')]:[...root.querySelectorAll('[title],[placeholder],[aria-label],input[type=submit]')];
 for(const node of elements){if(node.closest(protectedSelector))continue;for(const key of ['title','placeholder','aria-label']){const before=node.getAttribute(key);if(before){const after=translate(before);if(before!==after)node.setAttribute(key,after);}}if(node.matches('input[type=submit]'))node.value=translate(node.value);}
}
function flagImage(code){
 const node=document.createElementNS('http://www.w3.org/2000/svg','svg');node.setAttribute('viewBox','0 0 24 16');node.setAttribute('width','21');node.setAttribute('height','14');node.setAttribute('aria-hidden','true');node.classList.add('hub-language-flag');
 node.innerHTML=code==='ru'?'<path fill="#fff" d="M0 0h24v16H0z"/><path fill="#1859b8" d="M0 5.33h24v10.67H0z"/><path fill="#e34848" d="M0 10.67h24V16H0z"/>':code==='en'?'<path fill="#23467c" d="M0 0h24v16H0z"/><path stroke="#fff" stroke-width="4" d="m0 0 24 16M24 0 0 16"/><path stroke="#e14552" stroke-width="1.5" d="m0 0 24 16M24 0 0 16"/><path stroke="#fff" stroke-width="6" d="M12 0v16M0 8h24"/><path stroke="#d92e42" stroke-width="3" d="M12 0v16M0 8h24"/>':'<path fill="#168047" d="M0 0h24v16H0z"/><text x="12" y="7.5" text-anchor="middle" fill="#fff" font-size="3.8" font-family="Tahoma,Arial,sans-serif">لا إله إلا الله</text><text x="12" y="10.5" text-anchor="middle" fill="#fff" font-size="3.2" font-family="Tahoma,Arial,sans-serif">محمد رسول الله</text><path stroke="#fff" stroke-width=".7" d="M6 12.5h12m-12-.7v1.4"/>';
 return node;
}
function picker(){
 const host=document.createElement('span');host.className='hub-language';host.dir='ltr';host.setAttribute('translate','no');
 const chosen=languages.find(v=>v[0]===language),button=document.createElement('button');button.type='button';button.className='hub-language-toggle';button.setAttribute('aria-haspopup','menu');button.setAttribute('aria-expanded','false');button.setAttribute('aria-label',translate('Язык интерфейса'));button.append(flagImage(language),document.createTextNode(chosen[2]+' ▾'));
 const menu=document.createElement('div');menu.className='hub-language-menu';menu.setAttribute('role','menu');menu.setAttribute('aria-label',translate('Язык интерфейса'));menu.hidden=true;
 const heading=document.createElement('div');heading.className='hub-language-heading';heading.textContent=translate('Язык интерфейса');menu.append(heading);
 const portal=document.createElement('span');portal.className='hub-language hub-language-portal';portal.dir='ltr';portal.setAttribute('translate','no');
 const close=()=>{menu.hidden=true;button.setAttribute('aria-expanded','false');host.append(menu);portal.remove();};
 for(const [code,flag,abbreviation,native,english] of languages){const option=document.createElement('button');option.type='button';option.className='hub-language-option';option.setAttribute('role','menuitemradio');option.setAttribute('aria-checked',String(code===language));option.dataset.language=code;
  const icon=window.document.createElement('span');icon.className='hub-language-flagwrap';icon.append(flagImage(code));
  const labels=document.createElement('span'),name=document.createElement('strong'),caption=document.createElement('small');name.lang=code;name.textContent=native;caption.textContent=english;labels.append(name,caption);const check=document.createElement('span');check.textContent=code===language?'✓':'';check.className='hub-language-check';option.append(icon,labels,check);
  option.addEventListener('click',()=>{close();if(code===language)return;document.cookie='owrt_hub_language='+code+'; Max-Age=31536000; Path=/; SameSite=Lax'+(location.protocol==='https:'?'; Secure':'');location.reload();});menu.append(option);
 }
 button.addEventListener('click',()=>{const open=menu.hidden;document.querySelectorAll('.hub-language-menu').forEach(n=>n.hidden=true);document.querySelectorAll('.hub-language-toggle').forEach(n=>n.setAttribute('aria-expanded','false'));if(!open){close();return;}const bounds=button.getBoundingClientRect();portal.append(menu);document.body.append(portal);menu.hidden=false;const size=menu.getBoundingClientRect();let top=bounds.bottom+7;if(top+size.height>innerHeight-8&&bounds.top-size.height-7>=8)top=bounds.top-size.height-7;portal.style.left=Math.max(8,Math.min(document.documentElement.clientWidth-size.width-8,bounds.left))+'px';portal.style.top=Math.max(8,Math.min(innerHeight-size.height-8,top))+'px';button.setAttribute('aria-expanded','true');menu.querySelector('[aria-checked=true]').focus({preventScroll:true});});
 const keys=event=>{if(event.key==='Escape'){close();button.focus();}if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){event.preventDefault();const items=[...menu.querySelectorAll('button')];let index=items.indexOf(document.activeElement);index=event.key==='Home'?0:event.key==='End'?items.length-1:(index+(event.key==='ArrowDown'?1:-1)+items.length)%items.length;items[index].focus();}};host.addEventListener('keydown',keys);portal.addEventListener('keydown',keys);
 document.addEventListener('click',event=>{if(!host.contains(event.target)&&!portal.contains(event.target))close();});const blur=event=>{if(event.relatedTarget&&(host.contains(event.relatedTarget)||portal.contains(event.relatedTarget)))return;setTimeout(()=>{if(!host.contains(document.activeElement)&&!portal.contains(document.activeElement))close();},0);};host.addEventListener('focusout',blur);portal.addEventListener('focusout',blur);window.addEventListener('resize',close);host.append(button,menu);return host;
}
function mount(){
 const sidebar=location.pathname==='/'&&document.querySelector('.hubSidebarBrand');if(sidebar){const row=document.createElement('div');row.className='hub-language-brandrow';sidebar.before(row);row.append(sidebar,picker());}
 const phone=location.pathname==='/'&&document.querySelector('.hubPhoneBrand');if(phone)phone.append(picker());
 if(!sidebar&&!phone&&location.pathname==='/login'){const brand=document.querySelector('.brandTitle,.appBanner');if(brand){const row=document.createElement('div');row.className='hub-language-page-brand';brand.before(row);row.append(brand,picker());}}
 process(document);const observer=new MutationObserver(records=>{const roots=new Set();for(const record of records){if(record.type==='attributes')roots.add(record.target);else if(record.type==='characterData')roots.add(record.target);else for(const node of record.addedNodes)roots.add(node);}for(const root of roots)if(root.isConnected)process(root);});
 if(language!=='ru')observer.observe(document.body,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['title','placeholder','aria-label']});
}
for(const name of ['alert','confirm','prompt']){const native=window[name].bind(window);window[name]=(message,...args)=>native(translate(message),...args);}
if(language!=='ru')document.documentElement.dataset.hubLanguagePending='1';
const start=()=>{try{mount();}finally{delete document.documentElement.dataset.hubLanguagePending;}};
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start,{once:true});else start();
})();
