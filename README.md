# ztex-pydaemon

Linux / Unix 低延迟 Python 常驻执行服务与零依赖 POSIX C 薄客户端（`pyclient`）。

## 目录结构

- `pyclient.c`：纯 `libc` POSIX C 薄客户端（无 REPL、二进制帧协议、支持超时与 `SIGINT` 中断）。
- `ztex_py_daemon.py`：纯 Python 3 标准库常驻服务端（单线程 `selectors` + `os.fork()` CoW 子进程隔离 + `SIGKILL` 硬超时）。
- `Makefile`：编译、测试与安装脚本。
- `test_pydaemon.py`：端到端自动化测试套件（隔离、错误码、硬超时、`SIGINT`、大流传输）。

## 编译与测试

```bash
make
make test
make install   # 默认安装到 ~/.local/bin/{pyclient,ztex-py-daemon}
```

## 启动常驻服务端

```bash
# 纯标准库启动（零第三方依赖）
python3 ztex_py_daemon.py --socket "${XDG_RUNTIME_DIR:-/tmp}/ztex-py.sock"

# 可选预热常用科学计算库（子进程通过 fork CoW 零拷贝共享内存页）
python3 ztex_py_daemon.py \
  --socket "${XDG_RUNTIME_DIR:-/tmp}/ztex-py.sock" \
  --preload numpy,matplotlib.pyplot,matplotlib.backends.backend_pdf,sympy
```

## `pyclient` 用法

```bash
pyclient --ping
pyclient 'print(2 + 2)'
pyclient --timeout 10 --file script.py -- arg1 arg2
```

### 退出码契约（对齐 `wstp_client.c`）

| 退出码 | 含义 |
| ------ | ---- |
| `0` | 正常完成 |
| `1` | 参数错误 / 连接失败 / 传输或协议异常 |
| `2` | Python 语法错误或运行期未捕获异常 |
| `124` | 请求超时（服务端 `SIGKILL` 或客户端硬超时） |
| `130` | `SIGINT` 中断 |

## 性能调优提示

`--preload` 采用显式 `importlib.import_module` 逐项加载，不做任何隐式子模块展开。若用于 `matplotlib` 出图，请显式传入真正耗时的子模块而非仅传顶层包名：

```bash
python3 ztex_py_daemon.py \
  --socket "${XDG_RUNTIME_DIR:-/tmp}/ztex-py.sock" \
  --preload numpy,matplotlib.pyplot,matplotlib.backends.backend_pdf,sympy
```

若需把第三方库的懒加载缓存（如 `matplotlib` 字体表与 `mathtext` 语法树）也预热进父进程，可通过通用 `--init-file PATH`（可重复指定）在监听前显式执行预热脚本，例如 `warmup.py`：

```python
import io
import numpy as np
import matplotlib.pyplot as plt
import sympy as sp

buf = io.BytesIO()
fig, ax = plt.subplots(figsize=(2, 1.5))
ax.plot(np.linspace(0, 1, 4), np.linspace(0, 1, 4))
ax.set_title(r"$\sin(x)$")
fig.savefig(buf, format="pdf")
plt.close(fig)
```

```bash
python3 ztex_py_daemon.py --socket "${XDG_RUNTIME_DIR:-/tmp}/ztex-py.sock" --init-file warmup.py
```
