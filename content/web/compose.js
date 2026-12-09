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
/* The 📎 on a WeChat chat page: the picked files are uploaded at once (c and n first, so the server can refuse before
   reading a file), with the progress shown in the text box; then the page reloads and shows the send status.
   Without XHR the form is submitted normally. */
function wxbFile(inp){var f=document.getElementById('wxfile');if(!inp.files||!inp.files.length||!f||f.dataset.sent)return;
 for(var k=0;k<inp.files.length;k++)if(inp.files[k].size>1073741824){alert(inp.files[k].name+' 超过上限：单个文件最大 1 GB（与微信桌面版官方上限一致）');inp.value='';return}
 f.dataset.sent='1';var lab=inp.parentNode,t=document.querySelector('form.compose textarea'),ph=t&&t.placeholder;
 lab.classList.add('busy');function say(s){if(t){t.value='';t.placeholder=s}}
 if(!window.FormData||!window.XMLHttpRequest){f.submit();return}
 var d=new FormData();d.append('c',f.c.value);d.append('n',f.n.value);
 for(var i=0;i<inp.files.length;i++)d.append('f',inp.files[i],inp.files[i].name);
 var x=new XMLHttpRequest();x.open('POST',f.action);
 x.upload.onprogress=function(e){if(e.lengthComputable)say('上传中 '+Math.floor(e.loaded*100/e.total)+'%…')};
 x.onload=function(){var u=x.responseURL;if(x.status<300&&u){u=u.split('#')[0];
  if(u===location.href.split('#')[0]){location.hash='sendq';location.reload()}else location.replace(u+'#sendq');return}
  document.open();document.write(x.responseText);document.close()};
 x.onerror=function(){f.dataset.sent='';lab.classList.remove('busy');inp.value='';say('上传失败，请重试');
  setTimeout(function(){if(t)t.placeholder=ph},4000)};
 say('上传中…');x.send(d)}
/* iOS Safari and in-app web views (Telegram) do not shrink the page for the on-screen keyboard: a bar stuck to the
   bottom of the page stays behind the keyboard. While the visual viewport is clearly shorter than the window (keyboard
   up), the bar is fixed to the bottom edge of what is visible, and put back when the keyboard goes away. */
(function(){var c=document.querySelector('form.compose'),vv=window.visualViewport;if(!c||!vv||c.dataset.kb)return;c.dataset.kb='1';
 var ph=document.createElement('div');ph.className='kbph';ph.hidden=true;c.parentNode.insertBefore(ph,c);
 function fit(){var gap=window.innerHeight-vv.height;
  if(gap>80){var h=c.offsetHeight,want=(h+gap)+'px';
   /* the space the bar left, plus the keyboard: the newest message ends right above the bar */
   if(!c.classList.contains('kb')||ph.style.height!==want){ph.style.height=want;ph.hidden=false;c.classList.add('kb');
    if(window.__wxbDown)setTimeout(window.__wxbDown,60)}
   c.style.top=Math.round(vv.offsetTop+vv.height-c.offsetHeight)+'px'}
  else if(c.classList.contains('kb')){c.classList.remove('kb');c.style.top='';ph.hidden=true;if(window.__wxbDown)window.__wxbDown()}}
 vv.addEventListener('resize',fit);vv.addEventListener('scroll',fit);window.__wxbKb=fit;fit()})();
