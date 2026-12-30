"""One GPU, one resident model. Static graph for one complete acoustic frame."""
import hashlib, time
import torch
import torch.nn.functional as F
from han import START

def sync():
    if torch.cuda.is_available():
        torch.cuda.synchronize()
    return time.perf_counter()

def pick(logits, u, temp, nucleus=1.0):
    v,i=logits.float().topk(50,dim=-1)
    p=(v/temp).softmax(-1)
    if nucleus<1:
        p=p.masked_fill(p.cumsum(-1)-p>=nucleus,0.)
    c=p.cumsum(-1)
    return i.gather(1,(c<u*c[:,-1:]).sum(-1,keepdim=True).clamp_max(49))

def norm(x,m,scale=1):
    return F.rms_norm(x,(x.shape[-1],),m.weight,m.variance_epsilon/(scale*scale))

def rotate(x,c,s):
    a,b=x.chunk(2,-1)
    return x*c+torch.cat((-b,a),-1)*s

class Blocks:
    """The two queries in each GQA group have the same time index."""
    def __init__(self,model,scale=1):
        self.last=model.norm
        self.scale=scale
        self.layers=[]
        for i,block in enumerate(model.layers):
            a,m=block.self_attn,block.mlp
            assert a.num_key_value_groups==2 and a.head_dim==128 and a.q_proj.bias is None
            assert a.o_proj.bias is None and m.down_proj.bias is None and m.up_proj.bias is None
            qkv=torch.cat([a.q_proj.weight,a.k_proj.weight,a.v_proj.weight])
            up,down,out=m.up_proj.weight,m.down_proj.weight,a.o_proj.weight
            if scale!=1:
                # FP16 predictor block 2 reaches ~155k before down_proj. Fold inverse
                # scales into the two weights; do not clip or change the W8 package.
                factor=32 if i==2 else 1
                up=up/factor
                down=down*(factor/scale)
                out=out/scale
            gu=torch.cat([m.gate_proj.weight,up])
            self.layers.append((block,a,qkv,gu,out,down))

    def step(self,x,rot,kv,index,mask=None):
        b=x.shape[0]
        # x and both residual additions share the same scale; RMSNorm cancels it.
        if self.scale!=1:
            x=x/self.scale
        for l,(block,a,w,gu,out,down) in enumerate(self.layers):
            q,k,v=F.linear(norm(x,block.input_layernorm,self.scale),w).split([2048,1024,1024],-1)
            q=rotate(norm(q.view(b,8,2,128),a.q_norm),*rot)
            k=rotate(norm(k.view(b,8,1,128),a.k_norm),*rot)
            v=v.view(b,8,1,128)
            if mask is None:
                # Local residual predictor cache is reset on each new audio frame.
                if index:
                    old_k,old_v=kv[l]
                    k=torch.cat((old_k,k),dim=2)
                    v=torch.cat((old_v,v),dim=2)
                kv[l]=(k,v)
            else:
                K,V=kv[l]
                K.index_copy_(2,index,k)
                V.index_copy_(2,index,v)
                k,v=K,V
            y=F.scaled_dot_product_attention(q,k,v,attn_mask=mask,is_causal=False)
            x=x+F.linear(y.reshape(b,1024*2),out)
            g,u=F.linear(norm(x,block.post_attention_layernorm,self.scale),gu).chunk(2,-1)
            x=x+F.linear(F.silu(g)*u,down)
        return norm(x,self.last,self.scale)

class Engine:
    def __init__(self,bundle):
        self.talk,self.decoder,self.cfg,self.tok,self.lookup,self.spk=bundle
        self.device=self.spk.device
        self.tc=self.cfg.talker_config
        self.main=Blocks(self.talk.model)
        self.sub=Blocks(self.talk.code_predictor.model,scale=8 if self.spk.dtype==torch.float16 else 1)
        self.emb=self.talk.model.codec_embedding
        self.eos=self.tc.codec_eos_token_id
        assert isinstance(self.talk.code_predictor.small_to_mtp_projection,torch.nn.Identity)
        self.role=self.ids(START)
        assert len(self.role)==3
        cfg=self.cfg
        self.bos,self.eot,self.pad=self.text([self.lookup[i] for i in
            (cfg.tts_bos_token_id,cfg.tts_eos_token_id,cfg.tts_pad_token_id)])
        tc=self.tc
        pre=self.emb(torch.tensor([tc.codec_think_id,tc.codec_think_bos_id,tc.codec_language_id['chinese'],
                                   tc.codec_think_eos_id,tc.codec_pad_id,tc.codec_bos_id],device=self.device))
        self.codec_pad=pre[4]
        self.fixed=torch.cat((self.text(self.role),pre[:4]+self.pad,(self.spk+self.pad)[None],
                              (self.bos+self.codec_pad)[None]))
        self.end=(pre[5]+self.pad)[None]
        self.stride=int(self.decoder.total_upsample)
        assert self.stride==1920

    def ids(self,s):
        ids=self.tok.encode(s,add_special_tokens=False)
        missing=set(ids).difference(self.lookup)
        if missing:
            # Unseen multi-character merges may be split, never dropped or replaced.
            split=[]
            for i in ids:
                if i in self.lookup:
                    split.append(i)
                else:
                    for ch in self.tok.decode([i]):
                        split.extend(self.tok.encode(ch,add_special_tokens=False))
            if set(split).difference(self.lookup) or self.tok.decode(split,clean_up_tokenization_spaces=False)!=s:
                raise ValueError(f'Add scripts.txt and rebuild for BPE IDs {sorted(missing)}')
            ids=split
        return [self.lookup[i] for i in ids]

    def text(self,ids):
        return self.talk.text_projection(self.talk.model.text_embedding(torch.tensor(ids,device=self.device)))

    def prefill(self,lines):
        texts=[self.ids(line) for line in lines]
        lengths=[len(ids)+11 for ids in texts]
        padded=max(lengths)
        ids=torch.tensor([[0]*(padded-n)+t for t,n in zip(texts,lengths)],device=self.device)
        text=self.talk.text_projection(self.talk.model.text_embedding(ids))+self.codec_pad
        x=torch.zeros((len(lines),padded,1024),device=self.device,dtype=self.spk.dtype)
        for j,length in enumerate(lengths):
            x[j,-length:-length+9]=self.fixed
            x[j,-length+9:-2]=text[j,-(length-11):]
        x[:,-2]=self.eot+self.codec_pad
        x[:,-1]=self.end
        offset=padded-torch.tensor(lengths,device=self.device)
        pos=torch.arange(padded,device=self.device)[None]-offset[:,None]
        out=self.talk.model(inputs_embeds=x,attention_mask=(pos>=0).long(),
                            position_ids=pos.clamp_min(0),use_cache=True,return_dict=True)
        return out,offset,padded

    def residual(self,hidden,code,draws,rot):
        sub=self.talk.code_predictor
        local=[None]*len(self.sub.layers)
        self.sub.step(hidden,rot[0],local,0)
        vectors=[self.emb(code).squeeze(1)]
        codes=[code]
        for j in range(15):
            h=self.sub.step(vectors[-1],rot[j+1],local,j+1)
            code=pick(sub.lm_head[j](h),draws[:,j+1:j+2],.9)
            codes.append(code)
            vectors.append(sub.model.codec_embedding[j](code).squeeze(1))
        return torch.cat(codes,1),torch.stack(vectors,1).sum(1)+self.pad

class Slot:
    """Larger and compacted graphs share buffers. Index 0 is the next frame to write."""
    def __init__(self,e,cap,limit=448,prefix=96):
        self.e,self.cap,self.limit=e,cap,limit
        dev=e.device
        self.length=limit+prefix
        self.grid=torch.arange(self.length,device=dev)
        self.tick=torch.zeros(1,dtype=torch.long,device=dev)
        self.index=torch.zeros_like(self.tick)
        self.h=torch.zeros(cap,1024,dtype=e.spk.dtype,device=dev)
        self.left=torch.zeros(cap,dtype=torch.long,device=dev)
        self.seen=torch.zeros(cap,3072,dtype=torch.bool,device=dev)
        self.rand=torch.zeros(cap,limit,16,device=dev)
        self.out=torch.zeros(cap,limit,16,dtype=torch.long,device=dev)
        self.stop=torch.full((cap,),limit,dtype=torch.long,device=dev)
        self.kv=torch.zeros(len(e.main.layers),2,cap,8,self.length,128,device=dev,dtype=e.spk.dtype)
        self.graphs={}
        angle=self.grid.float()[:,None]*e.talk.model.rotary_emb.inv_freq.float()[None]
        angle=angle.repeat(1,2)
        self.rope=torch.stack([angle.cos(),angle.sin()],1).to(e.spk.dtype)
        self.subrot=[tuple(self.rope[j].unbind()) for j in range(16)]
        self.invalid=(torch.arange(3072,device=dev)>=2048)
        self.invalid[e.eos]=False

    def one(self,b):
        e=self.e
        rand=self.rand[:b].index_select(1,self.tick).squeeze(1)
        logits=e.talk.codec_head(self.h[:b]).float()
        logits=torch.where(self.seen[:b],torch.where(logits>=0,logits/1.05,logits*1.05),logits)
        logits.masked_fill_(self.invalid,-torch.inf)
        logits[:,e.eos].masked_fill_(self.tick<2,-torch.inf)
        cid=pick(logits,rand[:,:1],.8,.95)
        self.seen[:b].scatter_(1,cid,True)
        done=(cid[:,0]==e.eos)&(self.stop[:b]==self.limit)
        self.stop[:b].copy_(torch.where(done,self.tick,self.stop[:b]))
        frame,x=e.residual(self.h[:b],cid.masked_fill(cid==e.eos,0),rand,self.subrot)
        self.out[:b].index_copy_(1,self.tick,frame[:,None])
        mask=((self.grid[None]>=self.left[:b,None])&(self.grid[None]<=self.index))[:,None,None]
        rot=self.rope.index_select(0,self.index-self.left[:b])[:,:,None,None,:].unbind(1)
        self.h[:b].copy_(e.main.step(x,rot,self.kv[:,:,:b],self.index,mask))
        self.tick.add_(1)
        self.index.add_(1)

    def capture(self,widths):
        s=torch.cuda.Stream()
        s.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(s):
            for b in sorted(set(widths),reverse=True):
                for _ in range(2):
                    self.one(b)
                g=torch.cuda.CUDAGraph()
                with torch.cuda.graph(g,stream=s):
                    self.one(b)
                self.graphs[b]=g
        torch.cuda.current_stream().wait_stream(s)
        sync()

    def prepare(self,lines,seeds):
        e=self.e
        pre,left,n=e.prefill(lines)
        assert n<=self.length-self.limit and len(lines)<=self.cap
        b=len(lines)
        self.h[:b].copy_(pre.last_hidden_state[:,-1])
        self.left[:b].copy_(left)
        self.left[b:].zero_()
        self.index.fill_(n)
        self.tick.zero_()
        self.seen.zero_()
        self.stop.fill_(self.limit)
        self.kv.zero_()
        for i,layer in enumerate(pre.past_key_values.layers):
            self.kv[i,0,:b,:,:n].copy_(layer.keys)
            self.kv[i,1,:b,:,:n].copy_(layer.values)
        rands=[torch.rand(self.limit,16,generator=torch.Generator().manual_seed(seed)) for seed in seeds]
        self.rand[:b].copy_(torch.stack(rands))
        return pre

    def compact(self,active):
        ids=torch.tensor(active,device=self.h.device)
        m=len(active)
        for x in (self.h,self.seen,self.left,self.stop,self.rand,self.out):
            x[:m].copy_(x.index_select(0,ids))
        for layer in self.kv:
            layer[:,:m].copy_(layer.index_select(1,ids))

    def generate(self,lines,seeds,shrink=0):
        start=sync()
        self.prepare(lines,seeds)
        pre_s=sync()-start
        b=self.cap
        mapping=list(range(len(lines)))
        completed=[None]*len(lines)
        switched=None
        for tick in range(self.limit):
            self.graphs[b].replay()
            if tick%8!=7 and tick+1!=self.limit: continue
            stops=self.stop[:len(mapping)].tolist()
            active=[j for j,t in enumerate(stops) if t==self.limit]
            if active and (not shrink or b==shrink or len(active)>shrink):
                continue
            for j,t in enumerate(stops):
                if t<self.limit:
                    completed[mapping[j]]=self.out[j,:t].cpu()
            if not active: break
            self.compact(active)
            mapping=[mapping[i] for i in active]
            b=shrink
            switched=tick+1
        missing=[j for j,c in enumerate(completed) if c is None]
        if missing:
            raise ValueError(f'no EOS; retry with larger limit for {missing}')
        assert all(len(c)>=2 and 0<=int(c.min())<=int(c.max())<2048 for c in completed)
        return completed,dict(prefill_s=pre_s,acoustic_s=sync()-start,ticks=tick+1,switch=switched)

def seed(text):
    return int.from_bytes(hashlib.sha256(('radio-713:'+text).encode()).digest()[:8],'little')

def decode(e,codes,bs,budget):
    start=sync()
    order=sorted(range(len(codes)),key=lambda i:-len(codes[i]))
    wavs=[None]*len(codes)
    batches=[]
    while order:
        longest=len(codes[order[0]])
        count=max(1,min(bs,budget//longest))
        group,order=order[:count],order[count:]
        x=torch.nn.utils.rnn.pad_sequence([codes[j] for j in group],batch_first=True)
        y=e.decoder.chunked_decode(x.to(e.device).transpose(1,2).contiguous())[:,0].float().cpu()
        assert y.shape==(len(group),longest*e.stride) and torch.isfinite(y).all()
        for k,j in enumerate(group):
            wavs[j]=y[k,:len(codes[j])*e.stride].clone()
        batches.append(len(group))
    return wavs,dict(decode_s=sync()-start,groups=len(batches),max_group=max(batches))
