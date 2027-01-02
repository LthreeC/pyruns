---
layout: home

hero:
  name: "Pyruns"
  text: "让 pyr 替你等 GPU"
  tagline: "在终端提交训练，显存和空闲率达标后自动启动。<br>按任务名查日志、对比参数、重跑实验。"
  image:
    src: /gpu-queue.svg
    alt: "pyr show baseline 显示任务仍在排队，GPU 0 还有 15.4 GiB 空闲显存，未达到 20 GiB。"
  actions:
    - theme: brand
      text: 快速开始
      link: /getting-started
    - theme: alt
      text: 等卡与调参实测
      link: /showcase
    - theme: alt
      text: GitHub
      link: https://github.com/LthreeC/pyruns

features:
  - title: 让训练在后台等卡
    details: "指定卡数、每卡空闲显存、最低空闲率和持续时间。用 pyr show 查到是哪一项还没达标。"
    link: /cli-guide#gpu-queue
    linkText: 查看 GPU 队列规则
  - title: 找回每次运行的参数
    details: "Shell 任务保存命令。Python 配置任务按次保存启动输入，用 pyr diff 对比学习率、随机种子等参数。"
    link: /showcase#compare-runs
    linkText: 在 CPU 上试一次对比
  - title: 把多次实验放进一张表
    details: "用 pyr.record 记结论，pyr.track 记每一步的指标，再用 pyr export 导出各次运行的摘要。"
    link: /cli-guide#agent-quickstart
    linkText: 试跑记录和曲线示例
---

## 已经有训练脚本

在训练环境安装 Pyruns（Python 3.10+），把引号里的内容换成你平时的命令。下面使用 Bash。

```bash
python -m pip install -U pyruns
pyr exec -n baseline -d --gpu-queue 1-20GiB-70%-15s-2h \
  -c "python train.py --lr 0.0003 --seed 42"
pyr -w shell show baseline
```

等 1 张卡空出至少 20 GiB 显存，空闲率达到 70%，连续满足 15 秒后启动。最多排队 2 小时。已有多卡训练命令时，把第一项改成所需卡数，队列会等这些卡同时达标。用 `pyr -w shell wait baseline` 确认任务是否成功。

## 只想先试试命令行

装好后，在空目录里跑两次同一个任务，再回看第一次的输出。这个例子只需要 Python。

```bash
pyr exec -n smoke -c "python -V"
pyr -w shell run smoke
pyr -w shell log smoke@1
```

任务记录保存在项目的 [`_pyruns_` 目录](/configuration#layout)。已有 Bash 脚本时，用 `pyr exec -nt train --stdin < train.sh` 保存完整正文。运行 `pyr help record` 和 `pyr help track` 查看记录结果和曲线的 Python 示例，用 `pyr ui shell` 打开网页。

自动化脚本和 AI 助手可直接运行 `pyr help agent`，或查看[如何读取提交回执和核验结果](/cli-guide#automation)。

[命令行指南](/cli-guide) · [批量调参](/batch-syntax) · [配置指南](/configuration) · [Web 界面](/ui-guide)

<style>
.VPHomeHero .image-container .image-src {
  width: 100%;
  max-width: 520px;
  max-height: none;
}
@media (min-width: 960px) {
  .VPHomeHero.has-image .container .main { flex: 0 0 52%; }
  .VPHomeHero .heading .text { font-size: clamp(42px, 4.2vw, 56px); }
  .VPHomeHero .image .image-container { transform: none; }
  .VPHomeHero .main .tagline { font-size: clamp(18px, 1.85vw, 24px); }
}
</style>
