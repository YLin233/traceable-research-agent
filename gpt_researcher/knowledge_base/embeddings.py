"""Pinned BGE dense embedding; no model download during request handling."""
import os
import threading
import json
import hashlib
from pathlib import Path


class BGEEmbedding:
    def __init__(self, path, batch_size=4):
        self.path = Path(path)
        self.batch_size = max(1, min(16, int(os.getenv('RAG_EMBEDDING_BATCH', batch_size))))
        self._tokenizer = self._model = None
        self.lock = threading.RLock()
        self.dimension = 1024

    @property
    def tokenizer(self):
        with self.lock:
            if self._tokenizer is None:
                if not (self.path / 'config.json').exists():
                    raise RuntimeError('本地 BGE 模型尚未准备好，请运行 scripts/setup_rag.py。')
                from transformers import AutoTokenizer
                self._tokenizer = AutoTokenizer.from_pretrained(str(self.path), local_files_only=True)
            return self._tokenizer

    def embed(self, texts):
        with self.lock:
            import torch
            from transformers import AutoModel
            tokenizer = self.tokenizer
            if self._model is None:
                manifest = self.path / 'files.sha256.json'
                if not manifest.exists():
                    raise RuntimeError('模型尚未完成官方哈希校验，请运行 scripts/setup_rag.py')
                expected = json.loads(manifest.read_text(encoding='utf-8'))['pytorch_model.bin']
                with (self.path/'pytorch_model.bin').open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                        raise RuntimeError('本地模型文件哈希不匹配，请重新下载')
                device = os.getenv('RAG_DEVICE', 'cuda' if torch.cuda.is_available() else 'cpu')
                if device == 'cpu':
                    torch.set_num_threads(max(1, int(os.getenv('RAG_CPU_THREADS', '4'))))
                self._model = AutoModel.from_pretrained(str(self.path), local_files_only=True,
                                                        use_safetensors=False, weights_only=True).to(device).eval()
                if device.startswith('cuda'):
                    self._model.half()
            vectors = []
            for start in range(0, len(texts), self.batch_size):
                batch = tokenizer(texts[start:start+self.batch_size], padding=True, truncation=True,
                                  max_length=512, return_tensors='pt').to(self._model.device)
                with torch.inference_mode():
                    # BGE-M3 dense representation is normalized CLS pooling.
                    hidden = self._model(**batch).last_hidden_state[:, 0].float()
                    vectors.extend(torch.nn.functional.normalize(hidden, p=2, dim=1).cpu().tolist())
            return vectors
