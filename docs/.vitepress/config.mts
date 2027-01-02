import { defineConfig } from "vitepress";

export default defineConfig({
  base: "/pyruns/",
  lang: "zh-CN",
  title: "Pyruns",
  description: "用 pyr 在后台等待 GPU，按显存和空闲率自动启动训练。按运行编号查日志、对比 Python 配置快照，导出实验结果。",
  useWebFonts: false,
  themeConfig: {
    outline: { label: "本页内容" },
    search: {
      provider: "local",
      options: {
        miniSearch: {
          options: {
            // Segment Chinese prose and keep CLI flags like --gpu-queue searchable as a unit.
            tokenize: (text) => {
              const tokens: string[] = text.match(/--[a-z][a-z0-9-]*/gi) ?? [];
              if (!Intl.Segmenter) {
                return tokens.concat(text.split(/[^\p{L}\p{N}_]+/u).filter(Boolean));
              }
              const words = new Intl.Segmenter("zh-CN", { granularity: "word" }).segment(text);
              for (const word of words) {
                if (word.isWordLike) tokens.push(word.segment);
              }
              return tokens;
            },
          },
          searchOptions: { combineWith: "AND", fuzzy: false },
        },
        translations: {
          button: { buttonText: "搜索文档", buttonAriaLabel: "搜索文档" },
          modal: {
            displayDetails: "显示详情",
            resetButtonTitle: "清空搜索",
            backButtonTitle: "返回",
            noResultsText: "没有找到相关内容",
            footer: { selectText: "选择", navigateText: "切换", closeText: "关闭" },
          },
        },
      },
    },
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
        text: "使用指南",
        items: [
          { text: "命令行指南", link: "/cli-guide" },
          { text: "多行脚本", link: "/cli-guide#通过标准输入提交多行脚本" },
          { text: "GPU 队列", link: "/cli-guide#gpu-queue" },
          { text: "Agent 与 CI", link: "/cli-guide#automation" },
          { text: "批量调参", link: "/batch-syntax" },
          { text: "Web 界面", link: "/ui-guide" },
        ],
      },
      {
        text: "进阶参考",
        items: [
          { text: "Python 与 Web API", link: "/api-reference" },
          { text: "配置与文件布局", link: "/configuration" },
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
