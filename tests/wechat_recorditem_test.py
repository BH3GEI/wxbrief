"""Unit tests for WeChat forwarded chat-history (<recorditem>) parsing."""
import html
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'content'))
import wechat


def _wrap_record_xml(title, inner_record_xml, des=''):
    rec_esc = html.escape(inner_record_xml)
    return (
        f'<msg><appmsg><title>{title}</title><des>{des}</des>'
        f'<type>19</type><recorditem>{rec_esc}</recorditem></appmsg></msg>'
    )


def test_recorditem_basic_and_types():
    inner = """<recordinfo><datalist count="3">
      <dataitem datatype="1">
        <sourcename>孙江宁</sourcename>
        <sourcetime>2026-12-14 17:13</sourcetime>
        <datadesc>月交易流水20万之内，可以申请降低到0.31%</datadesc>
      </dataitem>
      <dataitem datatype="2">
        <sourcename>受尽委屈吗</sourcename>
        <sourcetime>2026-12-14 17:14</sourcetime>
      </dataitem>
      <dataitem datatype="8">
        <sourcename>孙江宁</sourcename>
        <sourcetime>2026-12-15 17:02</sourcetime>
        <datatitle>api技术对接需求表模版.xlsx</datatitle>
      </dataitem>
    </datalist></recordinfo>"""
    raw = _wrap_record_xml('孙江宁的聊天记录', inner).encode('utf-8')
    who, text = wechat._render(49, raw, is_group=False)
    assert who is None
    assert text.startswith('[聊天记录] 孙江宁的聊天记录\n')
    assert '[2026-12-14 17:13] 孙江宁: 月交易流水20万之内，可以申请降低到0.31%' in text
    assert '[2026-12-14 17:14] 受尽委屈吗: [图片]' in text
    assert '[2026-12-15 17:02] 孙江宁: [文件] api技术对接需求表模版.xlsx' in text


def test_recorditem_group_prefix_and_truncation():
    items = ''.join(
        f'<dataitem datatype="1"><sourcename>U{i}</sourcename><datadesc>msg {i}</datadesc></dataitem>'
        for i in range(18)
    )
    xml = _wrap_record_xml('很多消息', f'<recordinfo><datalist>{items}</datalist></recordinfo>')
    raw = ('wxid_sender123:\n' + xml).encode('utf-8')
    who, text = wechat._render(49, raw, is_group=True)
    assert who == 'wxid_sender123'
    assert text.startswith('[聊天记录] 很多消息\n')
    assert 'U0: msg 0' in text
    assert 'U11: msg 11' in text
    assert 'U12: msg 12' not in text
    assert '…(共18条)' in text


def test_recorditem_malformed_falls_back_to_des():
    raw = _wrap_record_xml('坏记录', '<not-valid-xml', des='孙江宁: 摘要兜底').encode('utf-8')
    who, text = wechat._render(49, raw, is_group=False)
    assert who is None
    assert text == '[聊天记录] 坏记录\n孙江宁: 摘要兜底'


if __name__ == '__main__':
    test_recorditem_basic_and_types()
    test_recorditem_group_prefix_and_truncation()
    test_recorditem_malformed_falls_back_to_des()
    print('ALL PASS')
