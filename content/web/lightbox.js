(function(){
/* Pictures and videos open in a viewer over the page, never as a bare file: the Lazycat client's webview and a phone
   home-screen app have no address bar and no back button, so a page that is just an image is a dead end. The viewer
   is one entry in the history: the phone's back gesture, the big 关闭 button, a tap on the dark area or Esc close it,
   and the chat stays where it was. */
var box=null,open=false;
function build(){
 box=document.createElement('div');box.id='lb';box.className='lb';box.hidden=true;
 box.setAttribute('role','dialog');box.setAttribute('aria-modal','true');box.setAttribute('aria-label','查看图片');
 box.innerHTML='<div class="lb-bar"><a class="lb-btn lb-dl" download>下载原图</a><button type="button" class="lb-btn lb-x" aria-label="关闭">✕ 关闭</button></div>'+
  '<div class="lb-stage"></div><div class="lb-tip">点空白处或「关闭」返回；点图片看原尺寸</div>';
 document.body.appendChild(box);
 box.querySelector('.lb-x').addEventListener('click',function(e){e.stopPropagation();close()});
 box.addEventListener('click',function(e){
  var t=e.target;
  if(t.tagName==='IMG'){box.classList.toggle('lb-full');return}
  if(t.closest('.lb-bar')&&!t.closest('.lb-x'))return;
  if(t.closest('video')||t.closest('.lb-dl'))return;
  close()});
}
function show(href,kind){
 if(!box)build();
 var st=box.querySelector('.lb-stage');st.innerHTML='';box.classList.remove('lb-full');
 var el;
 if(kind==='video'){el=document.createElement('video');el.controls=true;el.autoplay=true;el.setAttribute('playsinline','');el.src=href}
 else{el=document.createElement('img');el.alt='';
  var wait=document.createElement('div');wait.className='lb-wait';wait.textContent='正在加载原图…';st.appendChild(wait);
  el.onload=function(){wait.remove()};el.onerror=function(){wait.textContent='原图加载失败，可点「下载原图」再试'};el.src=href}
 st.appendChild(el);
 var dl=box.querySelector('.lb-dl');dl.href=href;dl.textContent=kind==='video'?'下载视频':'下载原图';
 box.querySelector('.lb-tip').textContent=kind==='video'?'点空白处或「关闭」返回':'点空白处或「关闭」返回；点图片看原尺寸';
 box.hidden=false;open=true;document.documentElement.classList.add('lb-on');
 try{history.pushState({lb:1},'')}catch(_){}
 box.querySelector('.lb-x').focus({preventScroll:true});
}
function hide(){
 if(!open)return;open=false;box.hidden=true;document.documentElement.classList.remove('lb-on');
 var v=box.querySelector('video');if(v){v.pause();v.removeAttribute('src');v.load()}
 box.querySelector('.lb-stage').innerHTML='';
}
function close(){
 if(!open)return;
 if(history.state&&history.state.lb){history.back()}else{hide()}   /* back pops our entry; popstate hides */
}
window.addEventListener('popstate',function(){if(open)hide()});
document.addEventListener('keydown',function(e){if(open&&(e.key==='Escape'||e.key==='Esc')){e.preventDefault();close()}});
/* capture phase: before the page-navigation handler, which would treat the tap as leaving the page */
document.addEventListener('click',function(e){
 var a=e.target.closest&&e.target.closest('a[data-kind][href]');
 if(!a||e.button||e.metaKey||e.ctrlKey||e.shiftKey)return;
 e.preventDefault();e.stopPropagation();
 show(a.getAttribute('href'),a.dataset.kind||'image');
},true);
})();
