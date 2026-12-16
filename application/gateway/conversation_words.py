"""Shared spoken request normalization, without execution or transport imports."""
import re

ACTION_LABEL=dict(toggle='切换',play='播放',pause='暂停',next='下一首',previous='上一首',stop='停止')
MUSIC_SHORT={'播放音乐':'play','暂停音乐':'pause','下一首':'next','上一首':'previous','停止音乐':'stop'}


def project_catalog_needed(text):
    # This selects an eager read, never tools or execution authority. Other
    # requests can still discover the current directory through native tools.
    value=spoken_request(text)
    if re.search(r'Home\s*Assistant|\bha\b|ha_',value,re.I) and not re.search(r'红外|遥控|原设备桥',value):
        return False
    return value.startswith(tuple(ACTION_LABEL.values())) or bool(re.search(
        r'红外|遥控|音响|音乐|台灯|开关|设备|speaker|infrared|capabilit|project',value,re.I))


def named_targets(text,devices):
    matches={(device['target'],start,start+len(name)) for device in devices
        for name in (device['name'],*device['aliases'])
        for start in range(len(text)) if text.startswith(name,start)}
    # A short alias inside a longer name is one mention; a separate occurrence
    # elsewhere in the sentence still names the other device.
    return {target for target,start,end in matches if not any(
        left<=start and end<=right and right-left>end-start for _,left,right in matches)}


def ir_confirmation(text,operation):
    value=spoken_request(text)
    if re.search(r'不要|不用|不想|不需要|不保存|不取消|别|先不|暂不|还没|没有|没确认|却|什么意思|怎么|如何|是否|能否|吗|[?？]',value):
        return False
    if operation=='save':
        return bool(re.search(r'保存|存下来|存起来|存好|记下来',value))
    return bool(re.fullmatch(r'(?:先|这次)?(?:取消|放弃|清除|删除)(?:(?:这次|本次|刚才的|这个|失败的|未成功的|未完成的)?(?:红外)?(?:学习|录入|采集)(?:记录)?)?(?:吧|了)?',value))


def spoken_request(text):
    """Trim boundary fillers/polite request forms, never internal negations."""
    value = text.strip().rstrip("。.!！").strip()
    value = re.sub(r"^(?:(?:嗯+|呃+|额+|啊+|哦+|好的|不好意思|抱歉|打扰一下)[，,\s]*)+", "", value)
    value, polite_question = re.subn(r"^(?:能不能|能否|可不可以|可否|可以|能)(?:请)?(?:帮我|替我|给我)?", "", value)
    if polite_question:value = value.rstrip("?？").removesuffix("吗")
    value = re.sub(r"^(?:麻烦|劳驾|请)(?:帮我|替我|给我)?", "", value)
    value = re.sub(r"(?:好吗|好不好|行不行|可以吗|行吗)[?？]?$", "", value)
    value = re.sub(r"吧[?？]?$", "", value)
    return value.strip(" ，,")


def local_command(text,catalog):
    """Match one complete request against the current device capabilities."""
    value=spoken_request(text)
    matches=[dict(target=item['target'],action=action) for item in catalog
        for action in item['actions'] if value==ACTION_LABEL[action]+item['name']
        or item['target']=='speaker' and MUSIC_SHORT.get(value)==action]
    return matches[0] if len(matches)==1 else None
