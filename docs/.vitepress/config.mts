import { defineConfig } from "vitepress";

export default defineConfig({
  base: "/pyruns/",
  lang: "zh-CN",
  title: "Pyruns",
  description: "用 pyr 在后台等待 GPU，按显存和空闲率自动启动训练。按运行编号查日志、对比 Python 配置快照，导出实验结果。",
  useWebFonts: false,
  themeConfig: {
    outline: { label: "本页内容" },
    nav: [
      { text: "快速开始", link: "/getting-started" },
      { text: "命令行指南", link: "/cli-guide" },
    ],
    sidebar: [
      {
        text: "快速开始",
        items: [
          { text: "安装与快速开始", link: "/getting-started" },
          { text: "实战 · 自动等卡与参数对比", link: "/showcase" },
        ],
      },
      {
        text: "核心指南",
        items: [
          { text: "配置架构详解", link: "/configuration" },
          { text: "批量生成语法", link: "/batch-syntax" },
          { text: "Web 界面操作", link: "/ui-guide" },
          { text: "命令行 CLI 控制", link: "/cli-guide" },
          { text: "GPU 队列", link: "/cli-guide#gpu-queue" },
        ],
      },
      {
        text: "进阶参考",
        items: [
          { text: "开发者 API", link: "/api-reference" },
          { text: "架构及设计理念", link: "/architecture" },
          { text: "文件系统性能测量", link: "/performance" },
        ],
      },
    ],
    socialLinks: [
      { icon: "github", link: "https://github.com/LthreeC/pyruns" },
    ],
  },
});
