/* The compose box on a chat page. One tap sends (the user typed it); the button is disabled at once so a double tap
   cannot post twice (the server also refuses a form nonce it has seen). WeChat jobs: the status block below the
   messages is refreshed every 2 s while a job is queued, being sent or waiting for late confirmation. */
function wxbCompose(f){var b=f.querySelector('button');if(f.dataset.sent||!f.text.value.trim())return false;
 f.dataset.sent='1';b.disabled=true;b.textContent='发送中…';return true}
/* the text box grows with its text up to 4 lines (CSS field-sizing does it where supported; this is for Safari) */
(function(){var t=document.querySelector('form.compose textarea');if(!t||t.dataset.grow)return;t.dataset.grow='1';
 function fit(){t.style.height='auto';t.style.height=Math.min(t.scrollHeight+2,124)+'px'}
 t.addEventListener('input',fit);fit()})();
(function(){var box=document.getElementById('sendqbox');if(!box||box.dataset.poll)return;box.dataset.poll='1';
 function tick(){if(window.__leaving)return;var q=document.getElementById('sendq');
  if(!q||!q.dataset.live){setTimeout(tick,10000);return}
  fetch('/wx/sendq?c='+encodeURIComponent(box.dataset.chat),{credentials:'same-origin',cache:'no-store'})
  .then(function(r){return r.text()}).then(function(h){box.innerHTML=h}).catch(function(){})
  .then(function(){setTimeout(tick,2000)})}
 setTimeout(tick,1500)})()
