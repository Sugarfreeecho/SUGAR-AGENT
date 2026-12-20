export const toolLabels = {
  browser_get_context: '读取浏览器上下文',
  browser_snapshot: '读取网页',
  browser_find: '查找页面内容',
  browser_click: '点击页面元素',
  browser_type: '填写内容',
  browser_navigate: '打开网页',
  browser_tabs: '查看标签页',
  browser_take_screenshot: '截取页面',
  browser_file_upload: '上传文件',
  browser_wait_for: '等待页面',
  browser_fill_form: '填写表单',
  browser_press_key: '键盘操作',
};

export const toolLabel = name => toolLabels[name] || name;
