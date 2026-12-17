export function setupUploads({request,currentChat,refresh}) {
  const el=(t,s='')=>{const n=document.createElement(t);n.textContent=s;return n};
  const open=el('button','大文件'),panel=el('dialog'),file=el('input'),state=el('p'),send=el('button','确认发送文件'),close=el('button','取消');
  open.id='bigfile';file.type='file'; panel.className='gc-wb';
  panel.append(el('h2','分片上传 · 以普通文件发送'),state,file,send,close);document.body.append(panel);document.querySelector('#extensions').append(open);
  let job;
  open.onclick=()=>{const c=currentChat();if(!c||job)return;file.value='';send.disabled=false;close.disabled=false;state.textContent=`${c.bot} · ${c.name||c.openid} · 5 至 200 MiB`;panel.showModal()};
  panel.oncancel=e=>{e.preventDefault();if(!close.disabled)close.click()};
  close.onclick=()=>{if(job){job.cancel=true;state.textContent='正在取消…';}else panel.close()};
  send.onclick=async()=>{
    const f=file.files[0],c=currentChat(); if(!c||job)return;
    if(!f||f.size<=5*1024**2||f.size>200*1024**2){state.textContent='请选择大于 5 MiB 且不超过 200 MiB 的文件';return;}
    const dest={bot:c.bot,kind:c.kind,chat:c.openid};const task=job={};file.disabled=send.disabled=true;
    const upload=(op,more={})=>request('upload',{...dest,op,key:task.key,...more},true);
    try{
      task.key=(await upload('start',{name:f.name,size:f.size})).key;
      for(let offset=0;offset<f.size;offset+=524288){
        if(task.cancel)break;
        const chunk=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result.split(',')[1]);r.onerror=reject;r.readAsDataURL(f.slice(offset,offset+524288))});
        const res=await upload('chunk',{offset,chunk});state.textContent=`暂存中 ${Math.floor(100*res.offset/f.size)}%`;
      }
      const now=currentChat();if(task.cancel||now?.bot!==dest.bot||now?.kind!==dest.kind||now?.openid!==dest.chat){panel.close();return;}
      close.disabled=true;task.submitted=true;state.textContent='正在由 QQ 合并分片并发送，请勿重复提交';
      const res=await request('send',{...dest,upload_key:task.key},true);state.textContent=res.detail||'QQ 已受理';refresh();file.value='';
    } catch(e){state.textContent=e.hint||'上传结果未知，请先核对 QQ 会话。';}
    finally{if(!task.submitted&&task.key)await upload('cancel').catch(()=>{});job=null;send.disabled=file.disabled=close.disabled=false;}
  };
}
