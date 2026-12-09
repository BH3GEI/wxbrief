function cpdraft(b){var t=b.dataset.t,o=b.textContent;
 function done(ok){b.textContent=ok?'已复制':'复制失败，请长按手动复制';setTimeout(function(){b.textContent=o},2000)}
 function old(){var a=document.createElement('textarea');a.value=t;a.setAttribute('readonly','');a.style.position='fixed';a.style.opacity='0';
  document.body.appendChild(a);a.select();a.setSelectionRange(0,t.length);var ok=false;try{ok=document.execCommand('copy')}catch(e){}a.remove();done(ok)}
 if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(function(){done(true)},old)}else{old()}}
/* Edit a draft in place. The textarea only exists while editing (auto refresh waits while it has text);
   the card's send button is disabled until the edit is saved or cancelled, so an unsaved text is never sent. */
function eddraft(b){var card=b.closest('.draft'),f=card.querySelector('form.edit'),body=card.querySelector('.db');
 if(f.querySelector('textarea'))return;
 var t=document.createElement('textarea');t.name='body';t.rows=Math.min(12,Math.max(3,body.textContent.split('\n').length+1));
 t.value=card.querySelector('[data-t]').dataset.t;
 var ok=document.createElement('button');ok.className='pri';ok.textContent='保存';
 var no=document.createElement('button');no.type='button';no.textContent='取消';
 var sends=card.querySelectorAll('form.send button');
 function lock(on){[].forEach.call(sends,function(x){x.disabled=on;x.title=on?'先保存或取消编辑':''});b.disabled=on}
 no.onclick=function(){t.remove();ok.remove();no.remove();f.hidden=true;body.hidden=false;lock(false)};
 f.appendChild(t);f.appendChild(ok);f.appendChild(no);f.hidden=false;body.hidden=true;lock(true);t.focus()}
