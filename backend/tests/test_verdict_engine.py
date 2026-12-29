from __future__ import annotations

import pytest

from backend.app.models.schemas import AnalyzeRequest, ClaimItem, ClaimResult, EvidenceItem, NormalizedEvent
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.verdict_engine import VerdictEngine


def _result(
    *,
    result_id: str,
    title: str,
    snippet: str,
    source_name: str,
    source_tier: str,
    published_at: str,
    url: str,
) -> SearchResult:
    return SearchResult(
        case_id="real_search",
        query="最近有个女网红脑出血死了真的假的",
        result_id=result_id,
        title=title,
        url=url,
        source_name=source_name,
        published_at=published_at,
        snippet=snippet,
        source_tier=source_tier,
    )


@pytest.mark.parametrize(('claim', 'snippet', 'expected'), [
    ('澄溪医院恢复门诊', '澄溪医院未恢复门诊。', 'refuted'),
    ('澄溪医院恢复门诊', '澄溪医院恢复门诊，仍未恢复住院服务。', 'supported'),
    ('澄溪医院恢复门诊', '澄溪医院未恢复门诊，已开放病房。', 'refuted'),
    ('澄溪医院恢复门诊', '澄溪医院暂未恢复夜诊。', 'insufficient'),
    ('澄溪医院恢复门诊', '澄溪医院未成年人门诊正常开放。', 'insufficient'),
    ('澄溪医院恢复门诊', '澄溪医院尚未恢复门诊。', 'refuted'),
    ('澄溪医院恢复门诊', '澄溪医院仍未恢复门诊。', 'refuted'),
    ('澄溪医院恢复门诊', '澄溪医院暂未恢复门诊。', 'refuted'),
    ('澄溪医院恢复门诊', '澄溪医院未曾恢复门诊。', 'refuted'),
    ('澄溪医院未恢复门诊', '澄溪医院已恢复门诊。', 'refuted'),
    ('澄溪医院尚未恢复门诊', '澄溪医院未恢复门诊。', 'supported'),
    ('澄溪医院恢复门诊', '澄溪医院未来恢复门诊。', 'insufficient'),
    ('澄溪医院恢复门诊', '澄溪医院未证实恢复门诊。', 'insufficient'),
    ('澄溪医院恢复门诊', '澄溪医院恢复门诊，暂未开放病房。', 'supported'),
    ('清潭大学举办讲座', '清潭大学举办讲座，北桥职校否认举办讲座。', 'supported'),
    ('清潭大学举办讲座', '清潭大学举办讲座，北桥大学否认举办讲座。', 'supported'),
    ('清潭大学举办讲座', '清潭大学举办讲座，校方否认举办讲座。', 'refuted'),
    ('清潭大学举办讲座', '清潭大学举办讲座，否认举办讲座筹备会。', 'supported'),
    ('松泉医院暂停挂号', '松泉医院暂停挂号，停办体检，后者消息不实。', 'supported'),
    ('松泉医院暂停挂号', '松泉医院暂停挂号，停办体检，前者消息不实。', 'refuted'),
    ('松泉医院停办体检', '松泉医院暂停挂号，停办体检，后者消息不实。', 'refuted'),
    ('松泉医院停办体检', '松泉医院暂停挂号，停办体检，前者消息不实。', 'supported'),
    ('白桦大学开放琴房', '白桦大学和青坪大学均未开放琴房。', 'refuted'),
    ('青坪大学开放琴房', '白桦大学和青坪大学均未开放琴房。', 'refuted'),
    ('白桦大学开放琴房', '白桦大学和青坪大学均已开放琴房。', 'supported'),
    ('云杉学校开放食堂', '云杉学校开放食堂？消息不实。', 'refuted'),
    ('云杉学校开放食堂', '云杉学校开放食堂?该消息不实。', 'refuted'),
    ('云杉学校开放食堂', '云杉学校开放食堂？', 'insufficient'),
    ('云杉学校开放食堂', '云杉学校开放食堂？消息尚未得到证实。', 'insufficient'),
    ('云杉学校开放食堂', '云杉学校开放食堂？白沙学校已开放食堂。', 'insufficient'),
    ('星河公司招聘200人', '星河公司招聘200人，并非招聘300人。', 'supported'),
    ('星河公司招聘300人', '星河公司招聘200人，并非招聘300人。', 'refuted'),
    ('星河公司招聘200人', '星河公司并非招聘300人。', 'insufficient'),
    ('青山地铁正常运行', '青山地铁正常运行。', 'supported'),
    ('青山地铁运行正常', '青山地铁运行正常。', 'supported'),
    ('青山地铁正常运行', '青山地铁正常运行，消息不实。', 'refuted'),
    ('青山地铁正常运行', '青山地铁未正常运行。', 'refuted'),
    ('青柳学校开设食堂', '青柳学校并未开设游泳课。', 'insufficient'),
    ('春江大学举办讲座', '春江大学发布通报，南山职校举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学的校友个人举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学和南山职校分别举办展览和讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学和南山职校分别举办讲座和展览。', 'supported'),
    ('春江大学举办讲座', '春江大学与南山职校共同举行讲座。', 'supported'),
    ('春江大学举办讲座', '春江大学发布通报，南山职校开展活动，随后举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学宣布，随后举办讲座。', 'supported'),
    ('春江大学举办讲座', '春江大学的校友个人举办讲座，春江大学也举办讲座。', 'supported'),
    ('清河医院开通夜诊', '清河医院发布通报，南山诊所并未开通夜诊。', 'insufficient'),
    ('清河医院开通夜诊', '清河医院发布通报，院方并未开通夜诊。', 'refuted'),
    ('清河医院暂停办理医保', '清河医院暂停办理挂号。', 'insufficient'),
    ('清河医院暂停办理医保', '清河医院并未暂停办理挂号。', 'insufficient'),
    ('清河医院暂停办理医保', '清河医院暂停办理医保业务。', 'supported'),
    ('清河医院恢复门诊', '清河医院未来将恢复门诊。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院计划恢复门诊，目前并未恢复门诊。', 'refuted'),
    ('清河医院恢复门诊', '清河医院原计划恢复门诊，现已恢复门诊。', 'supported'),
    ('春江大学举办讲座', '春江大学正在筹备举办讲座。', 'insufficient'),
    ('春江大学停课', '春江大学停课通知正在起草。', 'insufficient'),
    ('春江大学停课', '春江大学正在起草停课通知。', 'insufficient'),
    ('某公司已经完成收购某银行', '某公司计划收购某银行，交易仍需监管审批，目前尚未完成。', 'refuted'),
    ('某公司已经完成收购某银行', '某公司计划收购某银行，交易仍需监管审批。', 'insufficient'),
    ('某公司已经完成收购某银行', '某公司已完成收购某银行。', 'supported'),
    ('某公司已经完成收购某银行', '某公司计划收购某银行，另一笔交易尚未完成。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，审批尚未完成。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，交易尚未完成。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购另一家银行。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司拟完成收购长河银行。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，交易已完成。', 'supported'),
    ('春江大学举办讲座', '北山大学与春江大学分别举行展览和讲座。', 'supported'),
    ('春江大学举办讲座', '北山大学与春江大学分别举办讲座和展览。', 'insufficient'),
    ('春江大学举办讲座', '春江大学举办讲座，南山职校并未举办讲座。', 'supported'),
    ('春江大学举办讲座', '春江大学计划举办讲座，南山职校已举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学和南山职校共同筹备举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学与南山职校分别举办展览、举办讲座。', 'insufficient'),
    ('清河医院暂停办理医保', '清河医院暂停办理挂号，医保业务正常。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院原计划恢复门诊，南山诊所并未恢复门诊。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院恢复门诊，南山诊所并未恢复门诊。', 'supported'),
    ('清河医院恢复门诊', '清河医院原计划恢复门诊，目前尚未恢复门诊。', 'refuted'),
    ('清河医院开通夜诊', '清河医院发布通知，南山诊所开通夜诊，随后并未开通夜诊。', 'insufficient'),
    ('清河医院开通夜诊', '清河医院发布通知，南山诊所并未开通夜诊，随后已开通夜诊。', 'insufficient'),
    ('清河医院开通夜诊', '清河医院开通夜诊，南山诊所开通夜诊，随后并未开通夜诊。', 'supported'),
    ('清河医院开通夜诊', '清河医院发布通知，南山诊所开通夜诊，随后清河医院并未开通夜诊。', 'refuted'),
    ('清河医院开通夜诊', '清河医院发布通知，南山诊所开通夜诊，清河医院开通夜诊，随后并未开通夜诊。', 'conflicting'),
    ('清河医院开通夜诊', '清河医院开通了夜诊。', 'supported'),
    ('清河医院开通夜诊', '清河医院开通夜诊预约平台。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院拟于下月恢复门诊。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院发布通知，未来将恢复门诊。', 'insufficient'),
    ('清河医院恢复门诊', '清河医院并未恢复门诊，计划下月恢复门诊。', 'refuted'),
    ('清河医院开通夜诊', '清河医院与南山诊所分别开通午诊和夜诊。', 'insufficient'),
    ('清河医院开通夜诊', '南山诊所与清河医院分别开通午诊和夜诊。', 'supported'),
    ('春江大学举办讲座', '春江大学发布通报，南山中学的校友举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学发布通报，南山中学举行讲座，随后春江大学举办讲座。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，另一家公司尚未完成收购。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司尚未完成收购长河银行。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，审批已完成。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司否认已完成收购长河银行。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司未能完成收购长河银行。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司明确否认已经完成收购长河银行。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司未确认已完成收购长河银行。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司否认计划完成收购长河银行。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司确认已完成收购长河银行。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，交易未能完成。', 'refuted'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行，该消息不实。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，该消息不实。', 'refuted'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行，公司对此予以否认。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，公司对此予以否认。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，远山公司明确否认该消息。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行。该公司对此予以否认。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行。上述说法不属实。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，远山公司否认已完成收购长河银行。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，海川公司对此予以否认。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，海川公司称该消息不实。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，远山公司否认收购其他银行。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，另有传闻称高管离职，该消息不实。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，公司对此予以确认。', 'supported'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行，远山公司证实该消息。', 'supported'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，该消息尚未得到证实。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行，海川公司对此予以否认。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '远山公司计划收购长河银行，交易已完成，该消息不实。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行。远山公司明确否认该消息。', 'refuted'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，海川公司尚未证实此事。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，远山公司另有收购事项尚未证实。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，远山公司未证实该消息。', 'insufficient'),
    ('远山公司已经完成收购长河银行', '网传远山公司已完成收购长河银行，该消息已获证实。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，海川公司称消息不实。', 'supported'),
    ('远山公司已经完成收购长河银行', '远山公司已完成收购长河银行，该公司回应称上述消息不实。', 'refuted'),
    ('春江大学举办讲座', '春江大学和南山职校分别计划举办讲座和展览。', 'insufficient'),
    ('春江大学举办讲座', '南山职校和春江大学分别计划举办展览和讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学和南山职校分别举办展览和讲座，春江大学并未举办讲座。', 'refuted'),
    ('春江大学举办讲座', '春江大学和南山职校分别举办展览和讲座，春江大学也举办讲座。', 'supported'),
    ('春江大学举办讲座', '春江大学和南山职校分别举办展览和讲座，南山职校并未举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学与南山职校的学生举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学与南山职校的学生并未举办讲座。', 'insufficient'),
    ('春江大学举办讲座', '春江大学与南山职校共同举办讲座。', 'supported'),
    ('清河医院开通夜诊', '清河医院开通夜诊服务平台。', 'insufficient'),
    ('清河医院开通夜诊', '清河医院并未开通夜诊服务平台。', 'insufficient'),
    ('清河医院开通夜诊', '清河医院开通夜诊服务。', 'supported'),
    ('清河医院开通夜诊', '清河医院并未开通夜诊服务。', 'refuted'),
    ('青柳学校开设食堂', '青柳学校举办运动会。', 'insufficient'),
    ('青柳学校开设食堂', '青柳学校开设食堂。', 'supported'),
    ('青柳学校开设食堂', '青柳学校并未开设食堂。', 'refuted'),
    ('青柳学校并未开设食堂', '青柳学校并未开设游泳课。', 'insufficient'),
    ('青柳学校并未开设食堂', '青柳学校开设食堂。', 'refuted'),
    ('青柳学校否认开设食堂', '青柳学校否认开设游泳课。', 'insufficient'),
    ('青柳学校否认开设食堂', '青柳学校否认开设食堂。', 'supported'),
    ('青柳学校辟谣开设食堂', '青柳学校辟谣开设游泳课。', 'insufficient'),
    ('青柳学校全面开设食堂', '青柳学校并未开设游泳课。', 'insufficient'),
    ('白沙医院增设门诊', '白沙医院增设门诊，白沙医院并未扩建病房。', 'supported'),
    ('白沙医院增设门诊', '白沙医院并未扩建病房, 白沙医院增设门诊。', 'supported'),
    ('白沙医院扩建病房', '白沙医院并未扩建病房，白沙医院增设门诊。', 'refuted'),
    ('白沙医院增设门诊', '白沙医院举办讲座，绿洲医院并未增设门诊。', 'insufficient'),
    ('白沙医院增设门诊', '白沙医院增设门诊，绿洲医院并未增设门诊。', 'supported'),
    ('白沙医院增设门诊', '绿洲医院并未增设门诊。', 'insufficient'),
    ('白沙医院停课', '白沙医院并未停课。', 'refuted'),
    ('白沙医院并未停课', '白沙医院停课。', 'refuted'),
    ('白沙医院增设门诊', '近日白沙医院增设门诊。', 'supported'),
    ('白沙医院增设门诊', '据白沙医院公告，增设门诊。', 'supported'),
    ('白沙医院增设门诊', '白沙医院明确否认，增设门诊的报道。', 'refuted'),
    ('白沙医院增设门诊', '白沙医院公告：绿洲医院增设门诊。', 'insufficient'),
    ('白沙医院增设门诊', '白沙医院称绿洲医院增设门诊。', 'insufficient'),
    ('白沙医院没有增设门诊', '白沙医院增设了门诊。', 'refuted'),
    ('星河公司招聘2000人', '星河公司招聘2000人，工资并非8000元。', 'supported'),
    ('星河公司招聘6000人', '星河公司实际招聘2000人。', 'refuted'),
    ('白沙医院免费入场', '白沙医院门票收费50元。', 'refuted'),
    ('白桦大学停课', '白桦大学停课，消息不实。', 'refuted'),
    ('白桦大学开放琴房', '白桦大学开放琴房，消息不实。', 'refuted'),
    ('白桦大学并未开放琴房', '白桦大学开放琴房，消息不实。', 'supported'),
    ('白桦大学开放琴房', '白桦大学开放琴房，白桦大学辟谣。', 'refuted'),
    ('白桦大学开放琴房', '白桦大学明确否认，白桦大学开放琴房的说法。', 'refuted'),
    ('白桦大学开放琴房', '白桦大学如果开放琴房将通知学生。', 'insufficient'),
    ('白桦大学开放琴房', '据报道白桦大学并未开放琴房。', 'refuted'),
    ('白桦大学收购公司', '白桦大学收购青坪公司。', 'supported'),
    ('白桦大学新增专业', '白桦大学新增艺术学院。', 'insufficient'),
    ('松原集团投资企业', '松原集团投资春江公司。', 'supported'),
    ('松原集团投资企业', '松原集团投资春江大学。', 'insufficient'),
    ('松原集团投资企业', '松原集团并未投资春江公司。', 'refuted'),
    ('松原集团投资企业', '松原集团收购春江公司。', 'insufficient'),
    ('云溪大学设立院系', '云溪大学设立工程学院。', 'supported'),
    ('云溪大学设立院系', '云溪大学设立奖学金。', 'insufficient'),
    ('云溪大学设立院系', '云溪大学并未设立工程学院。', 'refuted'),
    ('松原集团投资企业', '松原集团投资基金由春江公司运营。', 'insufficient'),
    ('松原集团投资企业', '松原集团投资建设春江公司办公楼。', 'insufficient'),
    ('石桥大学停课', '记者报道：石桥大学并未停课。', 'refuted'),
    ('石桥大学停课', '石桥大学发布通知，明确否认停课。', 'refuted'),
    ('石桥大学停课', '石桥大学发布通知，今天上午停课。', 'supported'),
    ('石桥大学停课', '石桥大学若遇暴雨，将停课。', 'insufficient'),
    ('石桥大学停课', '石桥大学并未停课，若遇暴雨，将停课。', 'refuted'),
    ('石桥大学停课', '石桥大学若遇暴雨，石桥大学将停课。', 'insufficient'),
    ('石桥大学停课', '石桥大学若遇暴雨将停课，目前并未停课。', 'refuted'),
    ('石桥大学停课', '石桥大学停课，石桥大学再次否认。', 'refuted'),
    ('石桥大学邀请医生', '石桥大学发布通知，并未邀请医生。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举行讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学并未举行讲座。', 'refuted'),
    ('石桥大学举行讲座', '石桥大学举办讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举行展览。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学发布通知，青石大学举行讲座。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座，停课消息不实。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座，消息不实。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座，明确否认举办展览。', 'supported'),
    ('石桥大学举办讲座', '石桥大学若会议延期，将举办讲座。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学若会议延期，将举行讲座。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学发布通知，举行讲座。', 'supported'),
    ('石桥大学停课', '石桥大学停止上课。', 'supported'),
    ('石桥大学停课', '石桥大学没有停止上课。', 'refuted'),
    ('石桥大学并未停课', '石桥大学停止上课。', 'refuted'),
    ('石桥大学停课', '石桥大学若遇暴雨，今天将停课。', 'insufficient'),
    ('石桥大学开设食堂', '石桥大学设立食堂。', 'supported'),
    ('银港医院恢复门诊', '银港医院重启门诊。', 'supported'),
    ('银港医院恢复门诊', '银港医院并未重启门诊。', 'refuted'),
    ('银港医院恢复门诊', '银港医院重启住院业务。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后证实座谈会已经举行。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座后向学生发放了讲义。上述消息尚未得到证实。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座。上述消息尚未得到证实。白沙大学随后证实讲座已举行。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座。上述消息尚未得到证实。清江大学随后未证实讲座已举行。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座。上述消息尚未得到证实。清江大学随后证实座谈会已举行。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座。上述消息尚未得到证实。清江大学随后证实讲座筹备会已举行。', 'insufficient'),
    ('清江大学举办讲座', '清江大学举办讲座。上述消息尚未得到证实。另有消息。清江大学随后证实讲座已举行。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。白沙大学证实讲座已经举行。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方未证实讲座已经举行。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料，学校否认收费，校方否认了该消息。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了学校的学生代表大会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了学校的志愿者招募会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了由学校举办的教师座谈会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了学校的师生交流会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了宣传册的志愿者招募会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生分发了纪念品的老师培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了座谈会的教师培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了研讨会的教师培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防培训的教师座谈会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的志愿者招募活动。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了宣传册。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生分发了纪念品。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了座谈会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防培训。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了志愿者招募活动的资料。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了新编的宣传册。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的老师培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的辅导员培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的讲师培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防演练的辅导员座谈会。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊后组织医护人员参加了院内的医护人员培训班。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了学校的消防培训班。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防演练的教师座谈会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的志愿者培训班开班仪式。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义。该消息已得到证实，学校否认收费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义。该消息已得到证实，学校没有取消课程。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方未收取报名费，学校没有取消课程。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费，校方没有取消课程，学校没有安排晚自习。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方未收取报名费，消息尚未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方未收取报名费，消息不实。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义。此事尚未得到校方证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义！上述消息尚未获证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义。该消息未获证实。校方随后证实讲座已经举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方尚未确认下一场活动的时间，另有一项活动被取消。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊后组织医护人员参加了院内的急救培训班。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了新编的培训手册。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了学校的消防演练。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料的志愿者招募会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料的消息尚无官方确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料的消息已获校方证实。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料。上述消息尚未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，以上消息尚未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方尚未确认下周的演出安排。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费，校方否认收取材料费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练，校方表示并未占用上课时间。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了资料的志愿者培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防演练的教师培训班。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊后向患者发放指南，院方尚未确认病房启用日期。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未延长门诊时间，院方尚未确认病房启用日期。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料的消息尚未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生观摩消防演练。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练的师资培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练的说法有待核实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练一事尚待确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练并未落实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练的消息是假的。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生分发资料的志愿者培训班，培训内容包括整理。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放资料，校方否认收取报名费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加消防演练，学校没有收取费用。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未限制入场人数，现场坐满听众。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费的消息未获校方证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费，消息尚未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费，消息不实。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊后向患者发放指南的消息未经证实。', 'insufficient'),
    ('白沙学校开设书法课', '白沙学校开设书法课后向学生发放练习册的消息未经证实。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未在本周实现。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊未能如期落实。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未延长日间门诊时间。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未改变原有收费标准。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未收取报名费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生参加了消防演练。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织师生开展了专题研讨会。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了学习资料。', 'supported'),
    ('白沙学校开设游泳课', '白沙学校开设游泳课并未占用体育课时间。', 'supported'),
    ('白沙学校开设游泳课', '白沙学校开设游泳课后组织学生参加了水上安全培训。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后勤保障人员培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场安全管理培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未得到校方的确认。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊未落实。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊未最终实现。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊未获院方确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座未影响考试举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织学生讨论。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后举行安全培训。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未得到落实。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未最终实现。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未让扩建计划得以落实。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未要求增设病床的计划落实。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未得到院方正式确认。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未获得医院确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未成功举行。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未最终发生。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未发生过任何一次。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未影响考试举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未促成展览举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未让其他活动如期举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未得到校方明确确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织讨论。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后组织工作培训。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场掌声频频。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场掌声采集培训。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座后分发资料。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后举行座谈。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场掌声不断。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场气氛调研会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未发生过。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未实际开展。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未获官方证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未被学校确认。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未得到校方证实。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未正式实施。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未实际执行。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未落实到位。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未发生。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未成真。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未得到证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座并未证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座并没有安排考试。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座并未举办展览。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场安全培训。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座现场布置研讨会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举行讲座后勤人员培训班。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后续工作协调会。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后公开了消息。', 'supported'),
    ('石桥大学举办讲座', '石桥大学正常举行讲座。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未实现。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院重启夜诊并未落实。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未增加床位。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并未证实。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座了。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座当天发布了录像。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后公布了录像。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座现场座无虚席。', 'supported'),
    ('石桥大学举办讲座', '石桥大学并未举办讲座而是举行座谈会。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学并未举办讲座也未举行座谈会。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举行了两场免费讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举行过多场讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举行了一场公开讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举行了专题讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学没有举行讲座或展览。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座也未安排其他活动。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座筹备会和展览。', 'insufficient'),
    ('石桥大学开设食堂', '石桥大学开设食堂了。', 'supported'),
    ('石桥大学开设食堂', '石桥大学开设食堂并提供早餐。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊了。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊并延长接诊时间。', 'supported'),
    ('银港医院恢复夜诊', '银港医院并未恢复夜诊服务。', 'refuted'),
    ('银港医院恢复夜诊', '银港医院重启了夜诊预约系统。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院并未恢复夜班。', 'insufficient'),
    ('银港医院恢复夜诊', '银港医院重启夜班。', 'insufficient'),
    ('石桥大学开设足球班', '石桥大学并未开设足球课。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办未成年人健康讲座。', 'supported'),
    ('银港医院恢复门诊', '银港医院门诊已恢复。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举行讲座筹备会。', 'insufficient'),
    ('石桥大学举办义诊', '石桥大学没有举行义诊培训。', 'insufficient'),
    ('石桥大学开设食堂', '石桥大学并未开设食堂管理课程。', 'insufficient'),
    ('石桥大学举行义诊', '石桥大学举办了义卖。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办了讲座培训班。', 'insufficient'),
    ('石桥大学举行义诊', '石桥大学举办义诊，并未取消考试。', 'supported'),
    ('石桥大学举行义诊', '石桥大学并未取消考试，举办义诊。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座，校方否认取消考试。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座，取消考试的消息不实。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座，校方否认了该消息。', 'refuted'),
    ('石桥大学举办讲座', '石桥大学举办讲座，此次讲座的消息不实。', 'refuted'),
    ('北河银行调高利率', '北河银行调高利率，并未关闭网点。', 'supported'),
    ('银港医院恢复夜诊', '银港医院恢复夜诊，并未增设病床。', 'supported'),
    ('若水大学举办讲座', '若水大学举办讲座。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后向学生发放了讲义。该消息已得到证实，校方否认曾向学生收取报名费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后确认讲座已举行。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后证实讲座确已举办。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后证实讲座已经举行，学校否认收费。', 'supported'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后确认座谈会已举行。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后确认讲座已取消。', 'insufficient'),
    ('石桥大学举办讲座', '石桥大学举办讲座后发放资料。该消息未获证实。校方随后确认讲座已举行，校方否认举办讲座。', 'refuted'),
])
def test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected, title='公开信息'):
    item = EvidenceItem(
        title=title, snippet=snippet, source_name='公开报道', source_tier='A',
        url='https://example.com/notice', published_at='2026-01-02', relevance_reason='公开信息',
    )
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    result = results[0]
    assert result.verdict == expected
    assert {e.url for e in result.evidence} == (set() if expected == 'insufficient' else {item.url})


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('separator', ['', '，', '：', ',', ':'])
@pytest.mark.parametrize(('speaker', 'reply', 'expected'), [
    ('该公司', '上述消息不实', 'refuted'),
    ('远山公司', '这一说法不实', 'refuted'),
    ('公司', '经核实该消息不实', 'refuted'),
    ('该公司', '经核实，该消息不实', 'refuted'),
    ('远山公司', '上述消息属实', 'supported'),
    ('该公司', '该消息尚未得到证实', 'insufficient'),
    ('海川公司', '上述消息不实', 'unchanged'),
    ('海川公司', '该消息已获证实', 'unchanged'),
    ('远山公司', '另一笔交易的消息不实', 'unchanged'),
    ('该公司', '高管离职的传闻不实', 'unchanged'),
    ('该公司', '另一家公司已经完成收购，消息不实', 'unchanged'),
])
def test_completion_reply_keeps_speaker_and_scope(prefix, separator, speaker, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{speaker}回应称{separator}{reply}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('reference', ['这一消息', '该消息', '上述说法', '此消息'])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('该公司否认{ref}', 'refuted'),
    ('远山公司明确否认了{ref}', 'refuted'),
    ('该公司回应称，已否认{ref}', 'refuted'),
    ('公司表示：{ref}已被否认', 'refuted'),
    ('{ref}已被否认', 'refuted'),
    ('{ref}被远山公司明确否认', 'refuted'),
    ('{ref}已被该公司否认', 'refuted'),
    ('公司对{ref}予以否认', 'refuted'),
    ('远山公司对{ref}予以确认', 'supported'),
    ('{ref}已遭该公司否认', 'refuted'),
    ('{ref}已被证实', 'supported'),
    ('该公司确认{ref}', 'supported'),
    ('公司回应称，{ref}属实', 'supported'),
    ('{ref}尚未得到证实', 'insufficient'),
    ('海川公司否认{ref}', 'unchanged'),
    ('海川公司称：{ref}已被否认', 'unchanged'),
    ('{ref}已被海川公司否认', 'unchanged'),
    ('{ref}已被海川公司证实', 'unchanged'),
    ('海川公司对{ref}予以否认', 'unchanged'),
    ('{ref}未被否认', 'unchanged'),
    ('该公司没有否认{ref}', 'unchanged'),
    ('远山公司否认另一笔收购的消息', 'unchanged'),
    ('远山公司否认高管离职，{ref}已被否认', 'unchanged'),
    ('另一笔收购的消息已被否认', 'unchanged'),
])
def test_completion_reference_voice_and_scope(prefix, reference, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply.format(ref=reference)}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('modifier', ['正式', '明确', '公开', '郑重', '坚决'])
@pytest.mark.parametrize(('time', 'reference'), [('', '这一消息'), ('已', '该消息'), ('已经', '上述说法'), ('随后', '此消息')])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('远山公司{time}{modifier}否认{ref}', 'refuted'),
    ('{ref}{time}被远山公司{modifier}否认', 'refuted'),
    ('远山公司{time}{modifier}确认{ref}', 'supported'),
    ('{ref}{time}被远山公司{modifier}证实', 'supported'),
])
def test_completion_reply_modifiers(prefix, modifier, time, reference, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    clarification = reply.format(time=time, modifier=modifier, ref=reference)
    snippet = f'{prefix}远山公司已完成收购长河银行，{clarification}。'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('这一消息已被远山公司正式否认', 'refuted'),
    ('公司回应称：已正式否认这一消息', 'refuted'),
    ('该公司正式予以否认', 'refuted'),
    ('远山公司已正式否认了上述说法', 'refuted'),
    ('远山公司正式否认已完成收购长河银行', 'refuted'),
    ('远山公司尚未正式否认这一消息', 'unchanged'),
    ('该消息未被远山公司正式否认', 'unchanged'),
    ('远山公司没有正式否认这一消息', 'unchanged'),
    ('海川公司正式否认这一消息', 'unchanged'),
    ('这一消息已被海川公司正式否认', 'unchanged'),
    ('远山公司正式否认另一项交易的消息', 'unchanged'),
    ('该公司正式否认高管离职，消息不实', 'unchanged'),
    ('远山公司正式证实这一消息', 'supported'),
    ('该消息已被远山公司正式确认', 'supported'),
])
def test_completion_reply_modifier_scope(prefix, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('head', ['消息', '说法', '传闻'])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('远山公司正式否认已完成收购长河银行的{head}', 'refuted'),
    ('该公司否认了已经完成收购长河银行的{head}', 'refuted'),
    ('公司回应称，否认远山公司已完成收购长河银行的{head}', 'refuted'),
    ('远山公司对已完成收购长河银行的{head}予以否认', 'refuted'),
    ('已完成收购长河银行的{head}已被远山公司明确否认', 'refuted'),
    ('远山公司已完成收购长河银行的{head}被该公司否认', 'refuted'),
    ('已完成收购长河银行的{head}不实', 'refuted'),
    ('远山公司正式否认已完成收购长河银行的{head}，交易尚未完成', 'refuted'),
    ('远山公司正式证实已完成收购长河银行的{head}', 'supported'),
    ('远山公司已完成收购长河银行的{head}已被证实', 'supported'),
    ('远山公司正式否认计划收购长河银行的{head}', 'unchanged'),
    ('远山公司否认拟完成收购长河银行的{head}', 'unchanged'),
    ('远山公司否认已完成收购青河银行的{head}', 'unchanged'),
    ('远山公司否认已完成收购长河银行分行的{head}', 'unchanged'),
    ('远山公司否认海川公司已完成收购长河银行的{head}', 'unchanged'),
    ('海川公司否认已完成收购长河银行的{head}', 'unchanged'),
    ('已完成收购长河银行的{head}被海川公司否认', 'unchanged'),
    ('远山公司尚未否认已完成收购长河银行的{head}', 'unchanged'),
    ('已完成收购长河银行的{head}未被否认', 'unchanged'),
    ('远山公司否认已完成收购青河银行的{head}，交易尚未完成', 'unchanged'),
    ('远山公司否认已完成收购长河银行的{head}，另一笔交易已完成', 'refuted'),
])
def test_completion_reply_object_scope(prefix, head, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply.format(head=head)}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司正式否认已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行的说法已被该公司否认。', 'refuted'),
    ('远山公司证实已完成收购长河银行的消息。', 'supported'),
    ('远山公司否认计划收购长河银行的消息。', 'insufficient'),
    ('远山公司未否认已完成收购长河银行的消息。', 'insufficient'),
    ('远山公司已完成收购长河银行的消息。', 'insufficient'),
    ('远山公司已完成收购长河银行的消息尚未得到证实。', 'insufficient'),
    ('远山公司已完成收购长河银行的消息被海川公司否认。', 'insufficient'),
    ('远山公司已完成收购长河银行。远山公司正式否认已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行。已完成收购长河银行的消息被该公司否认。', 'refuted'),
    ('远山公司已完成收购长河银行。已完成收购长河银行的消息已经被远山公司否认。', 'refuted'),
    ('网传远山公司已完成收购长河银行。已完成收购长河银行的说法目前被该公司否认。', 'refuted'),
    ('网传远山公司已完成收购长河银行。已完成收购长河银行的传闻属实。', 'supported'),
    ('远山公司已完成收购长河银行。已完成收购长河银行的消息尚未得到证实。', 'insufficient'),
    ('远山公司已完成收购长河银行。已完成收购青河银行的消息已经被否认。', 'supported'),
    ('远山公司已完成收购长河银行。已完成收购长河银行的消息已经被海川公司否认。', 'supported'),
])
def test_completion_report_without_prior_reference(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('join', ['，', '并称', '，并称', '并表示：', ',并称,'])
@pytest.mark.parametrize(('reply', 'followup', 'expected'), [
    ('远山公司否认其已完成收购长河银行的消息', '交易尚未完成', 'refuted'),
    ('远山公司否认已完成收购长河银行的消息', '交易尚未完成', 'refuted'),
    ('该公司已明确否认其已经完成收购长河银行的说法', '另一笔交易已完成', 'refuted'),
    ('远山公司对其已完成收购长河银行的传闻予以否认', '审批尚未结束', 'refuted'),
    ('其已完成收购长河银行的消息已被远山公司否认', '交易尚未完成', 'refuted'),
    ('该消息已被该公司否认', '交易尚未完成', 'refuted'),
    ('远山公司证实其已完成收购长河银行的消息', '另一笔交易尚未完成', 'supported'),
    ('远山公司确认这一消息', '交易尚未完成', 'refuted'),
    ('海川公司否认其已完成收购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其子公司已完成收购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其已完成收购青河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其拟完成收购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其已完成并购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('其已完成收购长河银行的消息被海川公司否认', '交易尚未完成', 'unchanged'),
    ('远山公司尚未否认其已完成收购长河银行的消息', '另一笔交易尚未完成', 'unchanged'),
    ('远山公司否认高管离职', '其已完成收购长河银行的消息不实', 'unchanged'),
    ('海川公司回应', '其已完成收购长河银行的消息不实', 'unchanged'),
    ('远山公司确认其已完成收购长河银行的消息', '海川公司交易尚未完成', 'supported'),
])
def test_completion_reply_linked_clauses(prefix, join, reply, followup, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply}{join}{followup}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司否认其已完成收购长河银行的消息。', 'refuted'),
    ('远山公司否认其已完成收购长河银行。', 'refuted'),
    ('远山公司已完成收购长河银行并称交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认其已完成收购长河银行的消息，远山公司并称交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，其否认已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行，已完成收购长河银行的消息被其否认。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并否认另一消息。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并未说明原因。', 'refuted'),
    ('海川公司称远山公司已完成收购长河银行，否认其已完成收购长河银行的消息。', 'supported'),
    ('海川公司称远山公司已完成收购长河银行，其否认已完成收购长河银行的消息。', 'supported'),
    ('海川公司称远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行，海川公司并称交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，海川公司否认其已完成收购长河银行的消息并称交易尚未完成。', 'supported'),
    ('其否认已完成收购长河银行的消息。', 'insufficient'),
    ('据报道远山公司否认已完成收购长河银行。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司回应称，远山公司否认其已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司回应称，其否认已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司表示：经核实，否认其已完成收购长河银行的消息。', 'refuted'),
    ('远山公司证实其已完成收购长河银行的说法。', 'supported'),
    ('远山公司否认其已完成收购青河银行的消息并称交易尚未完成。', 'insufficient'),
    ('海川公司否认其已完成收购长河银行的消息。', 'insufficient'),
    ('其已完成收购长河银行的消息被否认。', 'insufficient'),
    ('远山公司已完成收购长河银行，海川公司称其已完成收购长河银行的消息不实。', 'supported'),
    ('远山公司已完成收购长河银行，海川公司回应，远山公司否认其已完成收购长河银行的消息。', 'supported'),
    ('远山公司已完成收购长河银行。其已完成收购长河银行的消息被该公司否认。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并称另一笔交易已完成。', 'refuted'),
])
def test_completion_pronoun_needs_local_actor(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('connector', ['并', '并且', '且', '同时'])
@pytest.mark.parametrize('verb', ['表示', '澄清', '重申', '指出', '补充说明'])
@pytest.mark.parametrize('separator', ['', '，'])
@pytest.mark.parametrize(('reply', 'followup', 'expected'), [
    ('远山公司否认其已完成收购长河银行的消息', '交易尚未完成', 'refuted'),
    ('该公司否认已完成收购长河银行的说法', '另一笔交易已完成', 'refuted'),
    ('其已完成收购长河银行的传闻被远山公司正式否认', '交易尚未完成', 'refuted'),
    ('远山公司确认这一消息', '交易尚未完成', 'refuted'),
    ('远山公司确认其已完成收购长河银行的消息', '青河银行的交易尚未完成', 'supported'),
    ('海川公司否认其已完成收购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其已完成收购青河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司否认其计划完成收购长河银行的消息', '交易尚未完成', 'unchanged'),
    ('远山公司未否认其已完成收购长河银行的消息', '其他交易尚未完成', 'unchanged'),
    ('远山公司否认高管离职的消息', '交易尚未完成', 'unchanged'),
])
def test_completion_coordinated_reply(prefix, connector, verb, separator, reply, followup, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply}{separator}{connector}{verb}{followup}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司已完成收购长河银行并且澄清：交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未得到证实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息并没有得到证实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息并不属实。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未被否认。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且明确表示交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并进一步澄清交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并同时澄清交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示交易尚未完成并重申还需监管批准。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且同时重申交易尚未完成。', 'refuted'),
    ('网传远山公司已完成收购长河银行，远山公司确认该消息并且指出交易尚未完成，另一项交易已完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示另一笔交易尚未完成并再次澄清交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示交易尚未完成并且表示交易仍需审批。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且重申，交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且承诺继续披露进展。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且否认另一项传闻。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息，远山公司并且澄清交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息，海川公司并且澄清交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示另一项交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示海川公司尚未完成交易。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成并购长河银行的消息并且表示交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并未说明原因。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且表示另一笔交易已完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且表示交易尚未完成，海川公司称消息属实。', 'refuted'),
])
def test_completion_connector_boundaries(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('negative', ['并未', '未', '并没有', '没有', '尚未'])
@pytest.mark.parametrize('verb', ['证实', '确认', '核实'])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('该消息{negative}被远山公司{verb}', 'insufficient'),
    ('上述说法{negative}被{verb}', 'insufficient'),
    ('这一传闻{negative}得到该公司明确{verb}', 'insufficient'),
    ('远山公司{negative}{verb}该消息', 'insufficient'),
    ('远山公司{negative}{verb}其已完成收购长河银行的消息', 'insufficient'),
    ('其已完成收购长河银行的消息{negative}被该公司{verb}', 'insufficient'),
    ('该消息{negative}被海川公司{verb}', 'unchanged'),
    ('海川公司{negative}{verb}该消息', 'unchanged'),
    ('远山公司{negative}{verb}已完成收购青河银行的消息', 'unchanged'),
    ('已完成收购青河银行的消息{negative}被远山公司{verb}', 'unchanged'),
    ('该消息{negative}被远山公司{verb}，另一笔交易已经完成', 'insufficient'),
    ('该消息{negative}被远山公司{verb}，远山公司明确否认该消息', 'refuted'),
    ('该消息{negative}被远山公司{verb}，远山公司正式确认该消息', 'supported'),
    ('该消息{negative}被远山公司{verb}，海川公司正式确认该消息', 'insufficient'),
])
def test_completion_verification_scope(prefix, negative, verb, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    clarification = reply.format(negative=negative, verb=verb)
    snippet = f'{prefix}远山公司已完成收购长河银行，{clarification}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司已完成收购长河银行，该消息并且未被远山公司证实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息并未被其核实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息尚未由远山公司核实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息尚未得到远山公司的确认。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息未被远山公司证实并且未被远山公司确认。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实并且重申交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未被海川公司证实并且表示交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，交易已完成。', 'supported'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，海川公司否认该消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司并未正式证实该消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司并未证实其已完成收购长河银行。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司并未证实该消息并且表示交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，远山公司已确认其已完成收购长河银行的消息。', 'supported'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实并且表示交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司正式核实，交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且表示该消息并未被远山公司证实。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司否认该消息并且表示该消息并未被远山公司证实。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司否认。', 'supported'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，海川公司称交易尚未完成。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司并没有证实另一笔交易的消息。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司并未确认其已完成收购长河银行分行的消息。', 'supported'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，远山公司否认已完成收购青河银行的消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息并未被远山公司证实，远山公司回应称，该消息属实。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司否认其已完成收购长河银行的消息并且表示交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且重申另一笔交易尚未完成。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司确认该消息并且重申交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行，该消息已被远山公司明确证实。', 'supported'),
    ('网传远山公司已完成收购长河银行，该消息并未被远山公司核实，远山公司否认其已完成收购长河银行的消息。', 'refuted'),
])
def test_completion_verification_followup(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('prefix', ['', '网传'])
@pytest.mark.parametrize('time', ['目前', '至今', '仍', '截至目前', '此前', '暂时'])
@pytest.mark.parametrize(('reply', 'expected'), [
    ('该消息{time}并未被远山公司证实', 'insufficient'),
    ('该消息{time}尚未得到证实', 'insufficient'),
    ('该消息{time}未被远山公司确认', 'insufficient'),
    ('该消息{time}未被远山公司核实', 'insufficient'),
    ('上述说法{time}并没有被正式证实', 'insufficient'),
    ('其已完成收购长河银行的消息{time}未被该公司核实', 'insufficient'),
    ('远山公司{time}并未证实该消息', 'insufficient'),
    ('该公司{time}没有确认其已完成收购长河银行的消息', 'insufficient'),
    ('远山公司确认该消息并且表示该消息{time}未被远山公司核实', 'insufficient'),
    ('该消息{time}未被远山公司核实并且表示交易尚未完成', 'refuted'),
    ('该消息{time}未被远山公司核实，远山公司明确确认该消息', 'supported'),
    ('该消息{time}未被远山公司核实，远山公司否认这一消息', 'refuted'),
    ('该消息{time}未被海川公司核实', 'unchanged'),
    ('海川公司{time}未确认该消息', 'unchanged'),
    ('远山公司{time}未确认其已完成收购青河银行的消息', 'unchanged'),
    ('已完成收购青河银行的消息{time}未被远山公司证实', 'unchanged'),
    ('该消息{time}未被远山公司否认', 'unchanged'),
    ('远山公司{time}未核实另一笔交易的消息，交易尚未完成', 'unchanged'),
    ('远山公司{time}明确否认该消息', 'refuted'),
    ('该消息{time}被远山公司正式确认', 'supported'),
])
def test_completion_timed_verification(prefix, time, reply, expected):
    claim = '远山公司已经完成收购长河银行'
    snippet = f'{prefix}远山公司已完成收购长河银行，{reply.format(time=time)}。'
    if expected == 'unchanged':
        expected = 'insufficient' if prefix else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司已完成收购长河银行，该消息目前仍未得到远山公司确认。', 'insufficient'),
    ('远山公司已完成收购长河银行，远山公司至今仍未正式证实该消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息目前并未被远山公司证实，海川公司确认该消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息目前并未被远山公司证实，另一笔交易已经完成。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息目前未获证实并且至今未被远山公司核实。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息目前未被远山公司证实并且明确否认该消息。', 'refuted'),
    ('网传远山公司已完成收购长河银行，该消息目前已被远山公司证实。', 'supported'),
    ('网传远山公司已完成收购长河银行，远山公司目前已明确确认该消息。', 'supported'),
    ('远山公司已完成收购长河银行，远山公司目前已正式否认其已完成收购长河银行的消息。', 'refuted'),
    ('远山公司已完成收购长河银行。已完成收购长河银行的消息至今未被远山公司证实。', 'insufficient'),
    ('远山公司已完成收购长河银行。远山公司目前并未证实该消息。', 'insufficient'),
    ('远山公司已完成收购长河银行，该消息目前未被证实，远山公司并且表示交易尚未完成。', 'refuted'),
])
def test_completion_timed_verification_boundaries(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('mark', ['？', '?'])
@pytest.mark.parametrize('in_title', [False, True])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize(('answer', 'expected'), [
    ('', 'insufficient'),
    ('消息不实。', 'denied'),
    ('上述说法属实。', 'confirmed'),
    ('这一消息已被该公司否认。', 'denied'),
    ('远山公司回应称，该消息不属实。', 'denied'),
    ('远山公司明确确认这一消息。', 'confirmed'),
    ('该消息尚未核实。', 'insufficient'),
    ('该消息目前并未被远山公司证实。', 'insufficient'),
    ('该消息未被否认。', 'insufficient'),
    ('海川公司否认该消息。', 'insufficient'),
    ('该消息已被海川公司确认。', 'insufficient'),
    ('远山公司否认已完成收购青河银行的消息。', 'insufficient'),
    ('远山公司确认其已完成收购长河银行的消息。', 'supported'),
    ('远山公司正式否认其已完成收购长河银行的消息。', 'refuted'),
    ('交易尚未完成。', 'refuted'),
    ('交易已完成。', 'supported'),
    ('另一笔交易尚未完成。', 'insufficient'),
    ('另一笔交易已完成。消息不实。', 'insufficient'),
    ('消息尚未核实。远山公司已完成收购长河银行。', 'supported'),
    ('消息尚未核实。远山公司尚未完成收购长河银行。', 'refuted'),
    ('消息不实。远山公司已完成收购长河银行。', 'denied_then_supported'),
    ('远山公司已完成收购青河银行。', 'insufficient'),
    ('海川公司已完成收购长河银行。', 'insufficient'),
    ('远山公司已完成收购长河银行。', 'supported'),
    ('远山公司尚未完成收购长河银行。', 'refuted'),
])
def test_completion_question_scope(mark, in_title, negative, answer, expected):
    claim = '远山公司已经完成收购长河银行'
    question = f'远山公司{"尚未" if negative else "已"}完成收购长河银行{mark}'
    title, snippet = (question, answer) if in_title else ('公开信息', question + answer)
    if expected == 'denied_then_supported':
        expected = 'supported' if negative else 'conflicting'
    elif expected in ('denied', 'confirmed'):
        expected = 'refuted' if (expected == 'denied') != negative else 'supported'
    test_explicit_subject_needs_event_and_local_polarity(claim, snippet, expected, title)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('远山公司已完成收购长河银行？消息不实。', 'refuted'),
    ('远山公司已完成收购长河银行？消息尚未核实。', 'insufficient'),
    ('远山公司已完成收购长河银行？远山公司回应称：交易尚未完成。', 'refuted'),
    ('远山公司未完成收购长河银行？该消息不实。', 'supported'),
    ('远山公司并未完成收购长河银行？上述消息属实。', 'refuted'),
    ('远山公司已完成收购长河银行？海川公司已完成收购青河银行？消息不实。', 'insufficient'),
    ('远山公司已完成收购青河银行？消息不实。', 'insufficient'),
    ('远山公司已完成收购青河银行？远山公司已完成收购长河银行。', 'supported'),
    ('远山公司已完成收购长河银行？交易尚未完成。远山公司已完成收购长河银行。', 'conflicting'),
    ('远山公司已完成收购长河银行？该消息尚未核实，远山公司确认该消息。', 'supported'),
    ('远山公司已完成收购长河银行？海川公司回应称：该消息不实。', 'insufficient'),
    ('远山公司已完成收购长河银行？该消息不实，另一笔交易已完成。', 'refuted'),
    ('网传远山公司已完成收购长河银行？该消息不实。', 'refuted'),
    ('远山公司已完成收购长河银行？。该消息属实。', 'supported'),
    ('远山公司已完成收购长河银行？该消息是否属实？', 'insufficient'),
    ('远山公司已完成收购长河银行。海川公司已完成收购青河银行？消息不实。', 'supported'),
    ('远山公司已完成收购长河银行，海川公司已完成收购青河银行？消息不实。', 'supported'),
    ('远山公司已完成收购长河银行？消息不实，远山公司已完成收购长河银行。', 'conflicting'),
    ('远山公司已完成收购长河银行？消息不实，远山公司尚未完成收购长河银行。', 'refuted'),
    ('远山公司已完成收购长河银行？该消息未获证实，远山公司已经完成收购长河银行。', 'supported'),
    ('远山公司已完成收购长河银行？该消息未获证实，远山公司尚未完成收购长河银行。', 'refuted'),
    ('远山公司已完成收购长河银行？海川公司否认该消息，远山公司已完成收购长河银行。', 'supported'),
    ('远山公司是否已完成收购长河银行？消息不实。', 'refuted'),
    ('远山公司已完成收购长河银行吗？消息不实。', 'refuted'),
    ('远山公司已完成收购长河银行？消息不实，海川公司已完成收购青河银行？', 'refuted'),
    ('远山公司已完成收购长河银行？消息不实。远山公司已完成收购长河银行？消息属实。', 'conflicting'),
    ('远山公司已完成收购长河银行？消息尚未核实，交易尚未完成。', 'refuted'),
    ('远山公司已完成收购长河银行？远山公司表示：该消息不实。', 'refuted'),
    ('远山公司已完成收购长河银行？远山公司表示，该消息属实。', 'supported'),
    ('远山公司已完成收购长河银行？该消息不实，海川公司已完成收购长河银行。', 'refuted'),
    ('远山公司已完成收购长河银行？消息不实，远山公司否认另一笔交易。', 'refuted'),
    ('远山公司已完成收购长河银行？消息尚未核实，另一笔交易已完成。', 'insufficient'),
])
def test_completion_question_boundaries(snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected)


@pytest.mark.parametrize('punctuation', ['，是真的吗？', ',是真的吗?', '，这是真的吗?', ',是否属实？'])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize(('answer', 'positive_result', 'negative_result'), [
    ('', 'insufficient', 'insufficient'),
    ('消息不实', 'refuted', 'supported'),
    ('消息属实', 'supported', 'refuted'),
    ('消息尚未核实', 'insufficient', 'insufficient'),
    ('海川公司否认该消息', 'insufficient', 'insufficient'),
    ('远山公司否认已完成收购青河银行的消息', 'insufficient', 'insufficient'),
    ('交易尚未完成', 'refuted', 'refuted'),
    ('消息不实，远山公司已完成收购长河银行', 'conflicting', 'supported'),
    ('消息尚未核实，远山公司尚未完成收购长河银行', 'refuted', 'refuted'),
])
def test_completion_followup_scope(punctuation, negative, answer, positive_result, negative_result):
    proposition = f'远山公司{"尚未" if negative else "已"}完成收购长河银行'
    expected = negative_result if negative else positive_result
    test_explicit_subject_needs_event_and_local_polarity(
        '远山公司已经完成收购长河银行', proposition + punctuation + answer, expected,
    )


@pytest.mark.parametrize(('title', 'snippet', 'expected'), [
    ('远山公司已完成收购长河银行', '是真的吗？消息不实', 'refuted'),
    ('远山公司尚未完成收购长河银行', '该消息是否属实？消息不实', 'supported'),
    ('公开信息', '网传远山公司已完成收购长河银行，属实吗？消息不实', 'refuted'),
    ('公开信息', '远山公司已完成收购青河银行，是真的吗？消息不实', 'insufficient'),
    ('公开信息', '海川公司已完成收购长河银行，是真的吗？消息不实', 'insufficient'),
    ('公开信息', '远山公司已完成收购长河银行，远山公司已完成收购青河银行，是真的吗？消息不实', 'supported'),
    ('公开信息', '远山公司已完成收购长河银行，是真的吗？消息不实，海川公司已完成收购青河银行', 'refuted'),
    ('公开信息', '远山公司已完成收购长河银行，是真的吗？消息不实，远山公司已完成收购青河银行，是真的吗？消息属实', 'refuted'),
    ('公开信息', '远山公司已完成收购长河银行，是真的吗？远山公司已完成收购长河银行', 'supported'),
    ('公开信息', '远山公司已完成收购长河银行，是真的吗？消息尚未核实。远山公司已完成收购长河银行', 'supported'),
    ('公开信息', '远山公司已完成收购长河银行，另一笔交易属实吗？消息不实', 'supported'),
])
def test_completion_followup_boundaries(title, snippet, expected):
    test_explicit_subject_needs_event_and_local_polarity('远山公司已经完成收购长河银行', snippet, expected, title)


@pytest.mark.parametrize(('claim', 'sources', 'expected', 'indices'), [
    ('青松大学开放阅览室', ['青松大学开放阅览室，青松大学并未开放阅览室。'], 'conflicting', [0]),
    ('青松大学并未开放阅览室', ['青松大学没有开放阅览室，青松大学开放阅览室。'], 'conflicting', [0]),
    ('青松大学开放阅览室', ['青松大学开放阅览室，青松大学并未开放阅览室。',
                       '青松大学开放阅览室。'], 'conflicting', [0, 1]),
    ('青松大学开放阅览室', ['青松大学开放阅览室，青松大学并未开放阅览室。',
                       '青松大学并未开放阅览室。'], 'conflicting', [0, 1]),
    ('青松医院开设夜诊', ['青松医院开设夜诊，白石医院发布公告，青松医院否认开设夜诊。'], 'conflicting', [0]),
    ('青松医院开设夜诊', ['青松医院开设夜诊，白石医院否认开设夜诊。'], 'supported', [0]),
    ('青松医院开设夜诊', ['青松医院并未开设夜诊，白石医院开设夜诊。'], 'refuted', [0]),
    ('青松医院开设夜诊', ['青松医院开设夜诊。', '青松医院发布公告，白石医院并未开设夜诊。'], 'supported', [0]),
    ('青松医院开设夜诊', ['青松医院并未开设夜诊。', '青松医院发布公告，白石医院开设夜诊。'], 'refuted', [0]),
    ('青松医院开设夜诊', ['青松医院开设夜诊。', '青松医院并未开设夜诊。'], 'conflicting', [1, 0]),
    ('青松医院开设夜诊', ['青松医院开设夜诊，青松医院辟谣。'], 'refuted', [0]),
    ('青松医院开设夜诊', ['网传青松医院开设夜诊，青松医院否认开设夜诊。'], 'refuted', [0]),
    ('青松医院恢复夜诊', ['网传青松医院恢复夜诊。青松医院并未恢复夜诊。'], 'refuted', [0]),
    ('青松大学并未停课', ['青松大学停课，青松大学并未停课。'], 'conflicting', [0]),
    ('青松大学举办讲座', ['青松大学举行讲座，青松大学没有举办讲座。'], 'conflicting', [0]),
    ('青松大学举办讲座', ['青松大学举行讲座，青松大学否认举办讲座的消息。'], 'refuted', [0]),
    ('青松大学停课', ['青松大学停课，青松大学发布公告，明确否认停课。'], 'conflicting', [0]),
    ('青松大学停课', ['青松大学停课，否认停课。'], 'conflicting', [0]),
    ('青松大学停课', ['青松大学停课，校方明确表示没有停课。'], 'conflicting', [0]),
    ('青松大学停课', ['青松大学并未停课，随后明确表示停课。'], 'conflicting', [0]),
    ('青松大学停课', ['青松大学停课，白石大学发布公告，明确否认停课。'], 'supported', [0]),
    ('青松大学停课', ['青松大学刚刚宣布停课，青松大学发布其他消息，校方明确否认。'], 'supported', [0]),
    ('青松大学停课', ['青松大学发布公告，院方明确否认停课。'], 'insufficient', []),
    ('青松大学停课', ['青松大学停课，院方明确否认停课。'], 'supported', [0]),
    ('青松大学停课', ['青松大学停课，院方明确否认停课的消息。'], 'supported', [0]),
    ('青松大学停课', ['青松大学停课，校方明确否认停课的消息。'], 'refuted', [0]),
    ('青松医院恢复夜诊', ['青松医院恢复夜诊，校方明确否认恢复夜诊的消息。'], 'supported', [0]),
    ('青松医院恢复夜诊', ['青松医院恢复夜诊，院方明确否认恢复夜诊的消息。'], 'refuted', [0]),
    ('青松医院恢复夜诊', ['青松医院恢复夜诊，校方明确否认恢复夜诊。'], 'supported', [0]),
    ('青松医院恢复夜诊', ['青松医院恢复夜诊，院方明确否认恢复夜诊。'], 'conflicting', [0]),
])
def test_independent_event_stances(claim, sources, expected, indices):
    items = [EvidenceItem(
        title='公开信息', snippet=text, source_name='公开报道', source_tier='A',
        url=f'https://example.com/{i}', published_at='2026-01-02', relevance_reason='公开信息',
    ) for i, text in enumerate(sources)]
    result = VerdictEngine()._evaluate_fact_claim(
        claim_text=claim, evidence_pool=items, subject_anchors=[claim[:4]],
    )
    assert result[0] == expected
    assert [item.url for item in result[3]] == [items[i].url for i in indices]


@pytest.mark.parametrize(('claim', 'title', 'body', 'publisher', 'expected'), [
    ('某演员在颁奖会上宣布退役', '某演员工作室发布声明', '网传“颁奖会宣布退役”为不实信息。',
     '某演员工作室', 'refuted'),
    ('青松中学将在2026年8月整月停课', '青松中学已正常开课', '青松中学整月停课传闻不实。',
     '青松教育报', 'refuted'),
    ('青松医院开设夜诊', '青松医院开设夜诊', '青松医院并未开设夜诊。', '青松医院', 'conflicting'),
    ('青松医院开设夜诊', '青松医院并未开设夜诊', '白石医院开设夜诊。', '青松医院', 'refuted'),
    ('青松医院开设夜诊', '青松医院开设夜诊', '白石医院否认开设夜诊。', '青松医院', 'supported'),
])
def test_title_and_body_cite_one_url(claim, title, body, publisher, expected):
    item = EvidenceItem(
        title=title, snippet=body, source_name=publisher, source_tier='A',
        url='https://example.com/notice', published_at='2026-01-02', relevance_reason='公开信息',
    )
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert (results[0].verdict, results[0].confidence) == (expected, 'medium')
    assert [e.url for e in results[0].evidence] == [item.url]


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('青松大学停课，院方否认停课，校方明确否认停课的消息。', 'refuted'),
    ('青松大学停课，院方否认停课，院方否认停课，校方明确否认停课的消息。', 'refuted'),
    ('院方否认停课，青松大学停课，校方明确否认停课的消息。', 'refuted'),
    ('青松大学停课，院方否认停课，校方明确否认停课的消息，院方否认停课。', 'refuted'),
    ('青松大学停课，院方否认停课，青松大学明确否认停课的消息。', 'refuted'),
    ('青松大学停课，院方否认停课，校方否认了该消息。', 'refuted'),
    ('青松大学停课，院方否认停课，校方明确否认停课。', 'conflicting'),
    ('青松大学停课，校方明确否认停课的消息，院方否认停课。', 'refuted'),
    ('青松大学停课，院方否认停课，院方明确否认停课的消息。', 'supported'),
    ('青松大学停课，院方否认停课，校方否认收费。', 'supported'),
    ('青松大学停课，院方否认停课，白石大学明确否认停课的消息。', 'supported'),
    ('青松大学停课，院方否认停课，青松大学附属医院明确否认停课的消息。', 'supported'),
    ('青松大学停课，院方否认停课，青松大学附属医院否认停课，校方明确否认停课的消息。', 'refuted'),
    ('青松大学停课，院方否认停课，否认停课的消息。', 'supported'),
])
def test_intervening_speaker_keeps_named_qualification(snippet, expected):
    claim = '青松大学停课'
    item = EvidenceItem(title='公告', snippet=snippet, source_name='公开报道', source_tier='A',
                        url='https://example.org/notice', published_at='2026-01-02', relevance_reason='原文')
    result = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )[0][0]
    assert (result.verdict, result.confidence, result.evidence) == (expected, 'medium', [item])


@pytest.mark.parametrize(('title', 'snippet', 'tier', 'expected'), [
    ('云杉学校开放食堂？', '消息不实。', 'A', 'refuted'),
    ('云杉学校开放食堂？', '消息不实。', 'B', 'insufficient'),
    ('云杉学校未开放食堂？', '消息系谣言。', 'B', 'insufficient'),
    ('公开信息', '云杉学校尚未开放食堂。', 'B', 'insufficient'),
    ('公开信息', '云杉学校开放食堂。', 'B', 'insufficient'),
])
def test_scoped_denial_across_title_and_body_respects_source_tier(title, snippet, tier, expected):
    item = EvidenceItem(
        title=title, snippet=snippet, source_name='公开报道', source_tier=tier,
        url='https://example.com/notice', published_at='2026-01-02', relevance_reason='公开信息',
    )
    verdict, _, _, _ = VerdictEngine()._evaluate_fact_claim(
        claim_text='云杉学校开放食堂', evidence_pool=[item], subject_anchors=['云杉学校'],
    )
    assert verdict == expected


@pytest.mark.parametrize(('claim', 'snippet', 'tier', 'expected'), [
    ('云溪大学开放食堂', '云溪大学发布通知，开放食堂，原有宿舍正常运行。', 'A', 'supported'),
    ('云溪大学开放食堂', '云溪大学开放食堂，原有宿舍运行正常。', 'A', 'supported'),
    ('云溪大学开放食堂', '云溪大学开放食堂，原有宿舍正常运行，校方否认开放食堂。', 'A', 'refuted'),
    ('云溪大学开放食堂', '云溪大学发布通知，开放食堂，原有宿舍正常运行。', 'B', 'insufficient'),
    ('青山公司设备停运', '青山公司设备停运，设备正常运行。', 'A', 'refuted'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，银港医院否认开设门诊。', 'A', 'conflicting'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，银港医院并未开设门诊。', 'A', 'conflicting'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，银港医院否认开设门诊。', 'B', 'insufficient'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，南河医院否认开设门诊。', 'A', 'supported'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，否认开设门诊。', 'A', 'supported'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，银港医院否认开设门诊部。', 'A', 'supported'),
    ('银港医院开设门诊', '银港医院开设门诊，南河医院发布公告，银港医院否认扩建病房。', 'A', 'supported'),
    ('银港医院开设门诊', '银港医院开设门诊，银港医院否认开设门诊。', 'A', 'refuted'),
])
def test_followup_scope_after_another_object_or_actor(claim, snippet, tier, expected):
    item = EvidenceItem(
        title='公开信息', snippet=snippet, source_name='公开报道', source_tier=tier,
        url='https://example.com/notice', published_at='2026-01-02', relevance_reason='公开信息',
    )
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert [e.url for e in results[0].evidence] == [item.url]


@pytest.mark.parametrize(('snippet', 'targets', 'expected'), [
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，后者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，后者尚未核实。', ('林海地铁', '东湾地铁'), ('supported', 'insufficient')),
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，前者消息不实。', ('林海地铁', '东湾地铁'), ('insufficient', 'supported')),
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，前者尚未核实。', ('林海地铁', '东湾地铁'), ('insufficient', 'supported')),
    ('林海地铁未正常运行的消息不实。东湾地铁正常运行。后者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁未正常运行的消息不实。东湾地铁正常运行。后者尚未核实。', ('林海地铁', '东湾地铁'), ('supported', 'insufficient')),
    ('林海地铁未正常运行的消息不实。东湾地铁正常运行。前者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'supported')),
    ('林海地铁未正常运行的消息不实。东湾地铁正常运行。前者属实。', ('林海地铁', '东湾地铁'), ('insufficient', 'supported')),
    ('东湾地铁运行不正常的消息属实，林海地铁未正常运行，后者消息系谣言。', ('东湾地铁', '林海地铁'), ('refuted', 'supported')),
    ('东湾地铁澄清：运行正常的消息不实，林海地铁正常运行，前者消息不实。', ('东湾地铁', '林海地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行的消息尚未核实，东湾地铁正常运行，后者消息不实。', ('林海地铁', '东湾地铁'), ('insufficient', 'refuted')),
    ('林海地铁正常运行，东湾地铁澄清：未正常运行的消息不实，前者消息不实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁澄清：未正常运行的消息不实，后者属实。', ('林海地铁', '东湾地铁'), ('supported', 'insufficient')),
    ('林海地铁正常运行的消息属实，东湾地铁未正常运行的消息不实，后者尚未核实。', ('林海地铁', '东湾地铁'), ('supported', 'insufficient')),
    ('林海地铁正常运行的消息属实，东湾地铁未正常运行的消息不实，前者消息不实。', ('林海地铁', '东湾地铁'), ('insufficient', 'supported')),
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，后者消息不实，前者属实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行的消息属实，东湾地铁正常运行，前者属实，后者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行的消息属实，售票机运行异常，后者消息不实。', ('林海地铁', '售票机'), ('supported', 'supported')),
    ('售票机未正常运行的消息不实，林海地铁正常运行，后者消息不实。', ('售票机', '林海地铁'), ('supported', 'refuted')),
    ('云溪大学食堂正常运行的消息属实，原有宿舍正常运行，后者不实。', ('云溪大学食堂', '云溪大学宿舍'), ('supported', 'refuted')),
    ('云溪大学食堂正常运行的消息尚未核实，原有宿舍运行不正常，后者不实。', ('云溪大学食堂', '云溪大学宿舍'), ('insufficient', 'supported')),
    ('林海地铁明确否认正常运行，东湾地铁正常运行的消息属实，前者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'supported')),
    ('林海地铁正常运行的消息属实，东湾地铁明确否认正常运行，后者属实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实，后者属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，后者属实，前者消息不实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实。后者属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行。前者消息不实，后者属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('东湾地铁正常运行。林海地铁正常运行。后者属实。前者不实。', ('东湾地铁', '林海地铁'), ('refuted', 'supported')),
    ('东湾地铁正常运行，林海地铁正常运行，后者消息系谣言，前者属实。', ('东湾地铁', '林海地铁'), ('supported', 'refuted')),
    ('林海地铁未正常运行，东湾地铁正常运行，前者消息不实，后者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁未正常运行，东湾地铁正常运行，前者属实，后者消息系谣言。', ('林海地铁', '东湾地铁'), ('refuted', 'refuted')),
    ('林海地铁正常运行，售票机运行不正常，后者属实，前者消息不实。', ('林海地铁', '售票机'), ('refuted', 'refuted')),
    ('云溪大学食堂正常运行，原有宿舍运行不正常。后者消息不实，前者属实。', ('云溪大学食堂', '云溪大学宿舍'), ('supported', 'supported')),
    ('云溪大学食堂正常运行，原有宿舍运行不正常，前者尚未核实，后者属实。', ('云溪大学食堂', '云溪大学宿舍'), ('insufficient', 'refuted')),
    ('云溪大学食堂正常运行，原有宿舍运行不正常，前者消息不实，后者尚未核实。', ('云溪大学食堂', '云溪大学宿舍'), ('refuted', 'insufficient')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息是假的，后者属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实，后者属实，前者属实。', ('林海地铁', '东湾地铁'), ('insufficient', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实，消息属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，后者消息不实，消息属实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实，另有通报，后者属实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息不实。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('林海地铁正常运行，东湾地铁正常运行，后者消息不实。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行，东湾地铁正常运行，前者消息系谣言。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('东湾地铁正常运行，林海地铁正常运行，后者消息系谣言。', ('东湾地铁', '林海地铁'), ('supported', 'refuted')),
    ('林海地铁正常运行，售票机运行不正常，前者消息不实。', ('林海地铁', '售票机'), ('refuted', 'refuted')),
    ('林海地铁正常运行，售票机运行不正常，后者消息不实。', ('林海地铁', '售票机'), ('supported', 'supported')),
    ('售票机运行不正常，林海地铁正常运行，前者的说法不属实。', ('售票机', '林海地铁'), ('supported', 'supported')),
    ('售票机运行不正常，林海地铁正常运行，后者消息属谣言。', ('售票机', '林海地铁'), ('refuted', 'refuted')),
    ('东湾地铁无法继续正常运行，林海地铁运行正常，前者不实。', ('东湾地铁', '林海地铁'), ('supported', 'supported')),
    ('东湾地铁无法继续正常运行，林海地铁运行正常，后者不实。', ('东湾地铁', '林海地铁'), ('refuted', 'refuted')),
    ('林海地铁运行不正常，东湾地铁运行不正常，前者消息系谣言。', ('林海地铁', '东湾地铁'), ('supported', 'refuted')),
    ('林海地铁运行不正常，东湾地铁运行不正常，后者消息系谣言。', ('林海地铁', '东湾地铁'), ('refuted', 'supported')),
    ('云溪大学食堂正常运行，原有宿舍运行不正常，前者消息不实。', ('云溪大学食堂', '云溪大学宿舍'), ('refuted', 'refuted')),
    ('云溪大学原有宿舍运行不正常，食堂正常运行，后者消息不实。', ('云溪大学宿舍', '云溪大学食堂'), ('refuted', 'refuted')),
])
@pytest.mark.parametrize('index', [0, 1])
@pytest.mark.parametrize('negative', [False, True])
def test_ordered_operation_denials(snippet, targets, expected, index, negative):
    claim = targets[index] + ('未' if negative else '') + '正常运行'
    verdict = expected[index]
    if negative and verdict != 'insufficient':
        verdict = 'supported' if verdict == 'refuted' else 'refuted'
    _assert_polarity(claim, '公开信息', snippet, verdict)


@pytest.mark.parametrize('claim', ['林海地铁正常运行', '林海地铁未正常运行'])
@pytest.mark.parametrize('title', ['林海地铁正常运行？', '林海地铁未正常运行?'])
@pytest.mark.parametrize('reply', ['消息尚未核实。', '该消息未经证实。', '报道有待确认。', '消息疑似谣言。'])
def test_unverified_operation_question(claim, title, reply):
    _assert_polarity(claim, title, reply, 'insufficient')


@pytest.mark.parametrize('claim', ['林海地铁正常运行', '林海地铁未正常运行'])
@pytest.mark.parametrize('title', ['林海地铁正常运行？', '林海地铁未正常运行?'])
@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('replies', [
    ('消息属实', '消息不实'),
    ('消息不实', '消息属实'),
    ('消息属实', '消息尚未核实'),
    ('消息尚未核实', '消息属实'),
    ('消息不实', '消息尚未核实'),
    ('消息尚未核实', '消息不实'),
    ('消息属实', '消息不实', '消息属实'),
    ('消息不实', '消息属实', '消息不实'),
    ('该消息系谣言', '报道未经证实', '消息属实'),
    ('消息属实', '消息属实', '该消息不实'),
    ('消息不实', '消息疑似谣言'),
    ('消息疑似谣言', '消息不实'),
    ('消息属实', '该消息未经证实'),
    ('该消息未经证实', '消息属实'),
])
def test_operation_question_with_unresolved_replies(claim, title, separator, replies):
    _assert_polarity(claim, title, separator.join(replies) + '。', 'insufficient')


@pytest.mark.parametrize(('reply', 'denied'), [('消息属实', False), ('消息不实', True)])
@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('negative_title', [False, True])
@pytest.mark.parametrize('negative_claim', [False, True])
def test_operation_question_with_repeated_agreement(reply, denied, separator, negative_title, negative_claim):
    title = '林海地铁' + ('未' if negative_title else '') + '正常运行？'
    claim = '林海地铁' + ('未' if negative_claim else '') + '正常运行'
    expected = 'refuted' if negative_title ^ negative_claim ^ denied else 'supported'
    _assert_polarity(claim, title, separator.join([reply, reply]) + '。', expected)


@pytest.mark.parametrize(('claim', 'snippet', 'expected'), [
    ('林海地铁正常运行', '消息属实，消息不实，林海地铁否认正常运行。', 'refuted'),
    ('林海地铁正常运行', '消息不实。消息属实。林海地铁确认正常运行。', 'supported'),
    ('林海地铁正常运行', '消息不实，消息属实，林海地铁明确否认正常运行。', 'refuted'),
    ('林海地铁正常运行', '消息属实，消息不实，林海地铁澄清：正常运行。', 'supported'),
    ('林海地铁正常运行', '消息属实，消息不实，林海地铁澄清：未正常运行。', 'refuted'),
    ('林海地铁正常运行', '消息属实，消息不实，东湾地铁澄清：正常运行。', 'insufficient'),
    ('林海地铁正常运行', '消息属实，消息不实，林海地铁售票机正常运行。', 'insufficient'),
    ('林海地铁正常运行', '消息属实，消息不实，林海地铁未正常运行。', 'refuted'),
    ('林海地铁正常运行', '消息属实，消息不实，东湾地铁正常运行。', 'insufficient'),
    ('东湾地铁正常运行', '消息属实，消息不实，东湾地铁正常运行。', 'supported'),
    ('林海地铁正常运行', '消息属实，消息不实，东湾地铁否认正常运行。', 'insufficient'),
    ('东湾地铁正常运行', '消息属实，消息不实，东湾地铁否认正常运行。', 'refuted'),
    ('林海地铁正常运行', '消息属实，东湾地铁正常运行，消息不实。', 'supported'),
    ('林海地铁正常运行', '消息属实，东湾地铁正常运行，消息属实，消息不实。', 'supported'),
    ('东湾地铁正常运行', '消息属实，东湾地铁正常运行，消息属实，消息不实。', 'insufficient'),
    ('林海地铁正常运行', '消息属实，后者消息不实。', 'supported'),
    ('林海地铁正常运行', '消息属实，消息不实，后者属实。', 'insufficient'),
])
def test_operation_reply_scope_and_clarification(claim, snippet, expected):
    _assert_polarity(claim, '林海地铁正常运行？', snippet, expected)


@pytest.mark.parametrize(('state', 'negative'), [('正常运行', False), ('未正常运行', True)])
@pytest.mark.parametrize('negative_claim', [False, True])
@pytest.mark.parametrize('separator', ['的', '，', '。'])
@pytest.mark.parametrize('reply', ['消息不实', '消息属实', '消息尚未核实'])
@pytest.mark.parametrize('prefix', ['', '消息属实，消息不实。'])
def test_operation_clarification_with_report(state, negative, negative_claim, separator, reply, prefix):
    title = '林海地铁正常运行？' if prefix else '公开信息'
    claim = '林海地铁' + ('未' if negative_claim else '') + '正常运行'
    snippet = f'{prefix}林海地铁澄清：{state}{separator}{reply}。'
    expected = 'insufficient'
    if reply != '消息尚未核实':
        refuted = negative ^ negative_claim ^ (reply == '消息不实')
        expected = 'refuted' if refuted else 'supported'
    _assert_polarity(claim, title, snippet, expected)


@pytest.mark.parametrize(('claim', 'snippet', 'expected'), [
    ('林海地铁正常运行', '林海地铁未正常运行的消息不实。', 'supported'),
    ('林海地铁正常运行', '林海地铁澄清:运行不正常的说法不属实。', 'supported'),
    ('林海地铁正常运行', '林海地铁澄清无法继续正常运行的传闻系谣言。', 'supported'),
    ('林海地铁正常运行', '林海地铁澄清：运行正常的报道未经证实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁澄清：未正常运行的消息疑似谣言。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁澄清：未正常运行的消息不实，消息属实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁澄清：未正常运行的消息不实。该消息尚未核实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁澄清：未正常运行的消息不实，消息不实。', 'supported'),
    ('林海地铁正常运行', '东湾地铁澄清：未正常运行的消息不实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁售票机未正常运行的消息不实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁正常运行，东湾地铁澄清：正常运行的消息不实。', 'supported'),
    ('东湾地铁正常运行', '林海地铁正常运行，东湾地铁澄清：正常运行的消息不实。', 'refuted'),
    ('林海地铁正常运行', '林海地铁未正常运行的消息不实，东湾地铁运行不正常。', 'supported'),
    ('云溪大学宿舍正常运行', '云溪大学食堂正常运行的消息尚未核实，原有宿舍未正常运行的消息不实。', 'supported'),
    ('云溪大学食堂正常运行', '云溪大学食堂正常运行的消息尚未核实，原有宿舍未正常运行的消息不实。', 'insufficient'),
])
def test_operation_report_scope(claim, snippet, expected):
    _assert_polarity(claim, '公开信息', snippet, expected)


@pytest.mark.parametrize('tier', ['B', 'C'])
@pytest.mark.parametrize(('title', 'snippet'), [
    ('公开信息', '林海地铁澄清：未正常运行的消息不实。'),
    ('公开信息', '林海地铁澄清：正常运行的消息不实。'),
    ('林海地铁正常运行？', '消息属实，消息不实。林海地铁澄清：未正常运行的消息不实。'),
    ('林海地铁正常运行？', '消息属实，消息不实。'),
    ('林海地铁未正常运行？', '消息不实。消息属实。'),
    ('林海地铁正常运行？', '消息属实，消息属实。'),
    ('林海地铁未正常运行？', '消息不实。消息不实。'),
    ('公开信息', '林海地铁正常运行，东湾地铁正常运行，前者消息不实，后者属实。'),
    ('林海地铁未正常运行？', '消息尚未核实。'),
    ('林海地铁未正常运行？', '消息不实。'),
])
def test_operation_replies_respect_source_tier(tier, title, snippet):
    _assert_polarity('林海地铁正常运行', title, snippet, 'insufficient', tier)


@pytest.mark.parametrize(('claim', 'title', 'snippet', 'expected'), [
    ('林海地铁正常运行', '林海地铁正常运行？', '消息不实。', 'refuted'),
    ('林海地铁正常运行', '林海地铁未正常运行？', '该消息属实。', 'refuted'),
    ('林海地铁正常运行', '林海地铁未正常运行？', '消息尚未核实。林海地铁正常运行。', 'supported'),
    ('林海地铁正常运行', '林海地铁未正常运行？', '消息尚未核实。东湾地铁正常运行。', 'insufficient'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，后者消息不实。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，东湾地铁正常运行，后者消息不实，前者尚未核实。', 'insufficient'),
    ('林海地铁未正常运行', '林海地铁正常运行？', '消息不实。', 'supported'),
    ('东湾地铁正常运行', '东湾地铁运行正常?', '该消息系谣言。', 'refuted'),
    ('林海地铁正常运行', '林海地铁无法继续正常运行？', '该消息属谣言。', 'supported'),
    ('林海地铁未正常运行', '林海地铁运行不正常？', '消息不实。', 'refuted'),
    ('林海地铁正常运行', '林海地铁正常运行？', '消息疑似谣言。', 'insufficient'),
    ('林海地铁正常运行', '东湾地铁正常运行？', '消息不实。', 'insufficient'),
    ('林海地铁正常运行', '林海地铁正常运行？', '尚待核实。', 'insufficient'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，东湾地铁正常运行，前者消息疑似谣言。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，售票机运行不正常，后者消息系谣言。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学发布通知，开放食堂，原有宿舍运行不正常。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学发布通知，开放食堂，原有宿舍无法继续正常运行。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学发布通知，开放食堂，原有宿舍未能正常运行。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学发布通知，原有宿舍运行不正常，开放食堂。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学发布通知，原有宿舍无法正常运行，开放食堂。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学开放食堂，白桦大学食堂运行不正常。', 'supported'),
    ('云溪大学开放食堂', '公开信息', '云溪大学未开放食堂，原有宿舍运行正常。', 'refuted'),
    ('云溪大学开放食堂', '公开信息', '云溪大学开放食堂，原有宿舍运行不正常，校方否认开放食堂。', 'refuted'),
    ('云溪大学开放食堂', '公开信息', '云溪大学开放食堂，原有宿舍运行不正常，消息不实。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂正常运行，原有宿舍运行不正常。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学原有宿舍运行不正常，食堂正常运行。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂运行不正常，原有宿舍正常运行。', 'refuted'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学原有宿舍正常运行，食堂运行不正常。', 'refuted'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学宿舍运行不正常。', 'insufficient'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学宿舍正常运行。', 'insufficient'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂无法继续正常运行。', 'refuted'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂正常运行，白桦大学食堂运行不正常。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '白桦大学食堂运行不正常，云溪大学食堂正常运行。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂正常运行，白桦大学食堂无法正常运行。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '云溪大学食堂运行不正常，白桦大学食堂正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁无法继续正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁不能再正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁不能够正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁未恢复正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行并不正常。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行异常。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁目前仍能正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁恢复正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，东湾地铁无法继续正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '东湾地铁运行不正常，林海地铁正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行不正常，东湾地铁正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，售票机运行不正常。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁售票机运行不正常。', 'insufficient'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行正常，消息不实。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁无法继续正常运行，消息不实。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行不正常，该消息属谣言。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，售票机运行不正常，林海地铁否认正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，售票机运行不正常，东湾地铁否认正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，售票机运行不正常，消息不实。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁正常运行，其他线路运行不正常。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁无法保证正常运行。', 'insufficient'),
    ('林海地铁无法继续正常运行', '公开信息', '林海地铁正常运行。', 'refuted'),
    ('林海地铁无法继续正常运行', '公开信息', '林海地铁没能正常运行。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '该消息属谣言。', 'supported'),
    ('北湾大学未开放琴房', '北湾大学未开放琴房？', '该消息属谣言。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学开放琴房？', '该消息属谣言。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '该消息疑似谣言。', 'insufficient'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，本公司否认。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司没有招聘80人', '公开信息', '星岭公司招聘80人，本公司否认。北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，星岭公司否认招聘80人。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，星岭公司否认该消息。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，北湾公司否认招聘80人。北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，本公司否认招聘90人。北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '北湾公司并非招聘90人。星岭公司招聘80人，本公司否认。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，北湾公司招聘90人，本公司否认。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人后本公司否认，北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人后北湾公司否认，北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，本公司否认招聘80人。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，本公司随后否认该消息。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，随后本公司否认。北湾公司并非招聘90人。', 'refuted'),
    ('云溪大学宿舍正常运行', '公开信息', '云溪大学食堂正常运行，原有宿舍运行不正常。', 'refuted'),
    ('云溪大学宿舍正常运行', '公开信息', '云溪大学食堂运行不正常，原有宿舍正常运行。', 'supported'),
    ('云溪大学宿舍正常运行', '公开信息', '云溪大学原有宿舍运行不正常，食堂正常运行。', 'refuted'),
    ('云溪大学宿舍正常运行', '公开信息', '云溪大学原有宿舍正常运行，食堂运行不正常。', 'supported'),
    ('云溪大学食堂正常运行', '公开信息', '白桦大学食堂正常运行，云溪大学食堂无法继续正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁无法继续正常运行，东湾地铁正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '东湾地铁正常运行，林海地铁无法继续正常运行。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，消息不实。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司没有招聘80人', '公开信息', '星岭公司招聘80人，消息不实。北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，消息不实。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，消息系谣言。北湾公司没有招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，传闻不属实，北湾公司并非招聘80人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人。北湾公司并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，北湾公司招聘90人，消息不实。', 'supported'),
    ('星岭公司没有招聘80人', '公开信息', '星岭公司招聘80人。北湾公司并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，并非招聘90人。', 'supported'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人。消息不实。北湾公司并非招聘90人。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁不正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁没能正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁没法正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁运行不正常。', 'refuted'),
    ('林海地铁运行不正常', '公开信息', '林海地铁正常运行。', 'refuted'),
    ('林海地铁运行不正常', '公开信息', '林海地铁运行正常。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁已正常运行。', 'supported'),
    ('林海地铁正常运行', '公开信息', '林海地铁未能正常运行。', 'refuted'),
    ('林海地铁不正常运行', '公开信息', '林海地铁正常运行。', 'refuted'),
    ('林海地铁不正常运行', '公开信息', '林海地铁没能正常运行。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息系谣言。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息纯属谣言。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息是假的。', 'supported'),
    ('北湾大学未开放琴房', '北湾大学未开放琴房？', '消息系谣言。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学开放琴房？', '消息系谣言。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学尚未开放琴房?', '该消息为谣言。', 'supported'),
    ('北湾大学开放琴房', '北湾大学没有开放琴房？', '传闻是谣言。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '该说法并不属实。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息尚未证实。', 'insufficient'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息系谣言，校方否认开放琴房。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁无法正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁未能正常运行。', 'refuted'),
    ('林海地铁正常运行', '公开信息', '林海地铁不能正常运行。', 'refuted'),
    ('林海地铁运行正常', '公开信息', '林海地铁运行正常。', 'supported'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息不实。', 'supported'),
    ('北湾大学未开放琴房', '北湾大学未开放琴房？', '消息不实。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学开放琴房？', '消息不实。', 'refuted'),
    ('北湾大学开放琴房', '北湾大学未开放琴房？', '消息尚未核实。', 'insufficient'),
    ('北湾大学开放琴房', '公开信息', '北湾大学未开放琴房预约系统。', 'insufficient'),
    ('北湾大学开放琴房', '公开信息', '北湾大学未开放琴房。', 'refuted'),
    ('北湾大学开放琴房', '公开信息', '北湾大学开放琴房，松江大学开放教室，前者消息不实。', 'refuted'),
    ('北湾大学开放琴房', '公开信息', '北湾大学开放琴房，松江大学开放教室，后者消息不实。', 'supported'),
    ('北湾大学开放琴房', '公开信息', '北湾大学开放琴房，松江大学开放琴房，前者消息不实。', 'refuted'),
    ('北湾大学开放琴房', '公开信息', '北湾大学未开放琴房，关闭教室，前者消息不实。', 'supported'),
    ('北湾大学开放琴房', '公开信息', '北湾大学未开放琴房，关闭教室，后者消息不实。', 'refuted'),
    ('北湾大学开放琴房', '公开信息', '北湾大学与松江大学分别未开放教室、琴房。', 'insufficient'),
    ('北湾大学开放琴房', '公开信息', '北湾大学与松江大学分别未开放琴房、教室。', 'refuted'),
    ('北湾大学开放琴房', '公开信息', '北湾大学与松江大学分别开放教室、琴房。', 'insufficient'),
    ('松江大学开放琴房', '公开信息', '北湾大学与松江大学分别未开放教室、琴房。', 'refuted'),
    ('星岭公司没有招聘90人', '公开信息', '星岭公司招聘80人，并非招聘90人。', 'supported'),
    ('星岭公司没有招聘90人', '公开信息', '星岭公司没有招聘90人，实际招聘80人。', 'supported'),
    ('星岭公司招聘90人', '公开信息', '星岭公司招聘80人，并非招聘90人。', 'refuted'),
    ('星岭公司招聘80人', '公开信息', '星岭公司招聘80人，东岭公司并非招聘90人。', 'supported'),
    ('星岭公司招聘90人', '公开信息', '星岭公司招聘80人，东岭公司并非招聘90人。', 'conflicting'),
    ('星岭公司招聘90人', '公开信息', '星岭公司招聘90人，东岭公司并非招聘90人。', 'supported'),
    ('星岭公司招聘90人', '公开信息', '星岭公司并未招聘90人，东岭公司招聘90人。', 'refuted'),
    ('星岭公司没有招聘90人', '公开信息', '星岭公司招聘90人，东岭公司并非招聘90人。', 'refuted'),
])
def test_polarity_review_boundaries(claim, title, snippet, expected):
    _assert_polarity(claim, title, snippet, expected)


def _assert_polarity(claim, title, snippet, expected, tier='A'):
    item = EvidenceItem(
        title=title, snippet=snippet, source_name='公开报道', source_tier=tier,
        url='https://example.com/notice', published_at='2026-01-02', relevance_reason='公开信息',
    )
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    if expected != 'insufficient':
        assert [e.url for e in results[0].evidence] == [item.url]


@pytest.mark.parametrize(('publisher', 'snippet', 'expected'), [
    ('北川市教育局', '网传全面停课一个月消息不实，学校下周正常上课。', 'insufficient'),
    ('北川市教育局', '网传全面停课一个月消息不实，北川市所有中学下周正常上课。', 'insufficient'),
    ('北川中学', '网传北川二中下周起全面停课一个月消息不实，学校下周正常上课。', 'insufficient'),
    ('北川中学', '网传北川二中下周起全面停课一个月消息不实。', 'insufficient'),
    ('北川中学', '北川二中发布通知，下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川中学', '北川市所有中学下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川市教育局', '北川中学发布通知，下周起全面停课一个月的消息不实。', 'refuted'),
    ('北川中学', '北川二中发布通知，该校下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川中学', '北川二中发布通知。该校下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川中学', '北川二中发布通知。下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川中学', '北川二中发布通知。另有消息。该校下周起全面停课一个月的消息不实。', 'insufficient'),
    ('北川中学', '北川二中发布通知。北川中学下周起全面停课一个月的消息不实。', 'refuted'),
    ('北川市教育局', '北川中学发布通知。该校下周起全面停课一个月的消息不实。', 'refuted'),
    ('北川市教育局', '据北川中学通知，下周起全面停课一个月的消息不实。', 'refuted'),
    ('北川市教育局', '北川中学下周起全面停课一个月，北川二中下周起全面停课一个月的消息不实。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月，北川中学本周起全面停课一个月的消息不实。', 'supported'),
    ('北川市教育局', '北川中学本周起全面停课一个月的消息不实，下周起全面停课一个月。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月的消息不实，北川二中下周起全面停课一个月。', 'refuted'),
    ('北川市教育局', '北川中学下周发布通知称全面停课一个月消息不实。', 'insufficient'),
    ('北川市教育局', '北川中学本周发布通知称下周起全面停课一个月消息不实。', 'refuted'),
    ('北川市教育局', '北川中学下周发布通知称北川二中下周起全面停课一个月消息不实。', 'insufficient'),
    ('北川市教育局', '北川中学下周起全面停课一个月，消息不实。', 'refuted'),
    ('北川市教育局', '网传北川中学下周起全面停课一个月，校方回应称该消息不实。', 'refuted'),
    ('北川市教育局', '北川中学下周起全面停课一个月，校方明确否认收费。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月，校方明确否认北川二中停课。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月，校方表示本周停课消息不实。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月，北川二中下周停课，校方已辟谣。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月，北川中学本周停课，校方明确否认。', 'supported'),
    ('北川市教育局', '北川中学下周起全面停课一个月。北川二中发布通知。该校表示消息不实。', 'supported'),
    ('北川市教育局', '网传北川中学本周起全面停课一个月消息不实，学校本周正常上课。', 'insufficient'),
    ('北川市教育局', '网传北川中学本周起全面停课一个月消息不实，学校下周正常上课。', 'insufficient'),
    ('北川市教育局', '网传北川中学全面停课一个月消息不实。', 'insufficient'),
    ('北川市教育局', '网传北川中学全面停课一个月消息不实，学校下周正常上课。', 'insufficient'),
    ('北川市教育局', '网传北川中学下周起全面停课一个月消息不实，学校下周正常上课。', 'refuted'),
    ('北川中学', '网传下周起全面停课一个月消息不实。', 'refuted'),
    ('北川市教育局', '北川中学下周起全面停课一个月。', 'supported'),
])
def test_school_closure_requires_same_school_and_week(publisher, snippet, expected):
    claim = '北川中学将从下周起全面停课一个月。'
    item = EvidenceItem(
        title='北川市教育局辟谣说明', snippet=snippet, source_name=publisher, source_tier='S',
        url='https://edu.example.cn/beichuan/2026-03-07', published_at='2026-03-07',
        relevance_reason='直接否定 claim。',
    )
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[item]),
        event=NormalizedEvent(title=claim, raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert results[0].confidence == ('low' if expected == 'insufficient' else 'high')
    if expected != 'insufficient':
        assert [e.url for e in results[0].evidence] == [item.url]


@pytest.mark.parametrize('publisher', ['北川市教育局', '北川中学'])
@pytest.mark.parametrize('reply', [
    '校方称消息不实', '校方表示消息不实', '校方明确否认', '校方已辟谣', '校方回应称该消息不实',
])
@pytest.mark.parametrize('order', [(0,), (0, 1), (1, 0)])
def test_school_closure_keeps_adjacent_denial(publisher, reply, order):
    claim = '北川中学将从下周起全面停课一个月。'
    assertion = '北川中学下周起全面停课一个月'
    items = [
        EvidenceItem(
            title='校方通知', snippet=snippet, source_name=publisher, source_tier='S',
            url=f'https://example.com/{index}', published_at='2026-03-07', relevance_reason='停课通知',
        )
        for index, snippet in enumerate([f'{assertion}，{reply}。', f'{assertion}。'])
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[items[i] for i in order]),
        event=NormalizedEvent(title=claim, raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert (results[0].verdict, results[0].confidence) == ('refuted', 'high')
    assert [e.url for e in results[0].evidence] == [items[0].url]


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize(('snippet', 'expected', 'indices'), [
    ('白沙学校发布通知。该校下周停课的消息不实。', 'supported', [1]),
    ('青柳学校下周发布通知称停课消息不实。', 'supported', [1]),
    ('据青柳学校通知，下周停课的消息不实。', 'conflicting', [0, 1]),
])
def test_school_closure_distinguishes_report_from_event(reverse, snippet, expected, indices):
    claim = '青柳学校下周停课。'
    items = [
        EvidenceItem(
            title='校方通知', snippet=text, source_name='青柳学校', source_tier='S',
            url=f'https://example.com/{index}', published_at='2026-03-07', relevance_reason='停课通知',
        )
        for index, text in enumerate([snippet, '青柳学校下周停课。'])
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items[::-1] if reverse else items),
        event=NormalizedEvent(title=claim, raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert [e.url for e in results[0].evidence] == [items[i].url for i in indices]


@pytest.mark.parametrize('reverse', [False, True])
def test_school_closure_cites_only_the_matching_report(reverse):
    claim = '青柳学校将于下周停课。'
    items = [
        EvidenceItem(
            title='校方通知', snippet=snippet, source_name='青柳学校', source_tier='S',
            url=f'https://example.com/{index}', published_at='2026-03-07', relevance_reason='停课通知',
        )
        for index, snippet in enumerate([
            '青柳学校本周停课的消息不实。',
            '白沙学校下周停课的消息不实。',
            '青柳学校下周停课。',
        ])
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items[::-1] if reverse else items),
        event=NormalizedEvent(title=claim, raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert (results[0].verdict, results[0].confidence) == ('supported', 'high')
    assert [e.url for e in results[0].evidence] == [items[2].url]


@pytest.mark.parametrize(('followup', 'stance'), [
    ('组织学生参加了研讨会的开幕仪式', 'supported'),
    ('组织学生参加了研讨会的闭幕仪式', 'supported'),
    ('组织学生参加了消防培训的结业仪式', 'supported'),
    ('组织学生参加了教师培训的开班仪式', 'supported'),
    ('组织学生参加了座谈会的筹备会', 'supported'),
    ('组织学生参加了校工会的职工大会', 'supported'),
    ('组织学生参加了学生会的年度大会', 'supported'),
    ('组织学生参加了研讨会的教师培训班开班仪式', 'insufficient'),
    ('向学生发放了宣传册的志愿者招募活动，石桥大学确认举办讲座', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学并未举办讲座', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，青柳大学举办了讲座', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，青柳大学并未举办讲座', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座筹备会', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，校方表示并未收取报名费', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座的消息尚未证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，学校否认收费，石桥大学举行了讲座', 'supported'),
    ('组织学生参加了座谈会的教师培训班，青柳大学举办讲座，石桥大学并未举行讲座', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，青柳大学并未举办讲座', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座后向学生发放了宣传册的招募活动', 'insufficient'),
    ('向学生发放了宣传册的开班仪式', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，消息不实', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，上述消息尚未证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，该消息未获校方证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座。消息不实', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座。上述消息尚未证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，校方否认举办讲座', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，石桥大学并未举办讲座', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，校方否认收费', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，另有一场演出的消息未获证实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，青柳大学举办了演出，消息不实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，石桥大学举办了演出，消息不实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，校方否认收费，上述消息尚未证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，石桥大学随后辟谣', 'refuted'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办讲座，校方举行了演出，消息不实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，消息未获石桥大学证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，该消息未获石桥大学证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，上述消息尚未获石桥大学证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座。该消息未获石桥大学证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座。上述消息尚未获石桥大学证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，消息未获校方证实', 'insufficient'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，该消息未获青柳大学证实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，另一场演出的消息未获石桥大学证实', 'supported'),
    ('组织学生参加了座谈会的教师培训班，石桥大学举办了讲座，青柳大学举办了讲座，消息未获石桥大学证实', 'supported'),
])
def test_followup_object_and_independent_assertion(followup, stance):
    claim = '石桥大学举办讲座'
    snippets = [claim + '后' + followup + '。', '石桥大学并未举办讲座。']
    items = [
        EvidenceItem(
            title='公开信息', snippet=snippet, source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate(snippets)
    ]
    for sources in (items[:1], items, items[::-1]):
        args = dict(
            request=AnalyzeRequest(raw_input=claim, mock_evidence=sources),
            event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
            claims=[ClaimItem(claim=claim, claim_type='fact')],
        )
        engine = VerdictEngine()
        for result in (engine.evaluate(**args)[0][0], engine.evaluate_with_source(**args).claim_results[0]):
            if len(sources) == 1:
                expected = (stance, [] if stance == 'insufficient' else [items[0].url],
                            'low' if stance == 'insufficient' else 'medium')
            elif stance == 'supported':
                expected = ('conflicting', [items[1].url, items[0].url], 'medium')
            elif stance == 'refuted':
                expected = ('refuted', [item.url for item in sources], 'high')
            else:
                expected = ('refuted', [items[1].url], 'medium')
            assert (result.verdict, [e.url for e in result.evidence], result.confidence) == expected


@pytest.mark.parametrize(('first', 'second', 'expected', 'indices'), [
    ('石桥大学发布通知，明确否认停课。', '石桥大学停课。', 'conflicting', [0, 1]),
    ('石桥大学发布通知，明确否认停课。', '石桥大学并未停课。', 'refuted', [0, 1]),
    ('石桥大学若会议延期，将停课。', '石桥大学并未停课。', 'refuted', [1]),
    ('石桥大学发布通报，青石大学停课。', '石桥大学并未停课。', 'refuted', [1]),
    ('石桥大学没有停止上课。', '石桥大学停课。', 'conflicting', [0, 1]),
])
@pytest.mark.parametrize('reverse', [False, True])
def test_independent_sources_retain_explicit_denial(first, second, expected, indices, reverse):
    claim = '石桥大学停课'
    snippets = [first, second]
    if reverse:
        snippets.reverse()
    items = [
        EvidenceItem(
            title='公开信息', snippet=snippet, source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate(snippets)
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert {e.url for e in results[0].evidence} == {items[1 - i if reverse else i].url for i in indices}


@pytest.mark.parametrize(('event', 'equivalent'), [
    ('举行义诊', '举办了义诊'),
    ('举办讲座', '举行过讲座'),
    ('举办讲座', '举办讲座了'),
    ('举办讲座', '举办讲座并发布录像'),
    ('举办讲座', '举办讲座，并发布录像'),
    ('举办讲座', '举行了讲座并发布了录像'),
    ('恢复夜诊', '重启了夜诊服务'),
    ('恢复夜诊', '重启了夜诊'),
    ('重启门诊', '恢复了门诊'),
    ('开设食堂', '设立了食堂'),
    ('设立食堂', '开设过食堂'),
    ('停课', '停止了上课'),
    ('停止上课', '停课了'),
])
@pytest.mark.parametrize(('claim_prefix', 'negative_source', 'expected'), [
    ('', False, 'supported'),
    ('并未', False, 'refuted'),
    ('', True, 'conflicting'),
])
def test_equivalent_actions_with_aspect_preserve_sources(event, equivalent, claim_prefix, negative_source, expected):
    subject = '石桥大学'
    claim = subject + claim_prefix + event
    snippets = [subject + equivalent + '。']
    if negative_source:
        snippets.append(subject + '并未' + event + '。')
    items = [
        EvidenceItem(
            title='公开信息', snippet=snippet, source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate(snippets)
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert [e.url for e in results[0].evidence] == [item.url for item in reversed(items)]
    assert results[0].confidence == 'medium'


@pytest.mark.parametrize(('event', 'denial', 'positive', 'expected', 'indices'), [
    ('举办讲座', '举办讲座后组织学生参加了学校的学生代表大会。该消息已获校方证实', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了学校的教师座谈会', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了学校的志愿者招募会，学校没有收取费用', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了学校的师生交流会', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了宣传册的志愿者招募会', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了纪念品的老师培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后组织学生参加了座谈会的教师培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后组织学生参加了研讨会的教师培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后组织学生参加了消防培训的教师座谈会', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了资料的志愿者招募活动', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了宣传册', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了纪念品', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了座谈会', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了消防培训', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了志愿者招募活动的资料', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了资料的老师培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了资料的辅导员培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了资料的讲师培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后组织学生参加了学校的消防培训班', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了讲义。该消息已得到证实，学校否认收费', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放了讲义。该消息已得到证实，学校没有发布海报', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放资料，校方未收取报名费，学校没有取消课程', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了消防演练的教师座谈会', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了讲义。此事尚未得到校方证实', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放了新编的培训手册', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了学校的消防演练', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放资料，另有一场演出的消息尚未得到证实', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座并未收取报名费，校方也没有取消当天的课程', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座并未收取报名费，校方否认收取材料费', '并未举办讲座', 'conflicting', [1, 0]),
    ('恢复夜诊', '恢复夜诊后向患者发放指南，院方尚未确认新病房启用日期', '并未恢复夜诊', 'conflicting', [1, 0]),
    ('恢复夜诊', '恢复夜诊后组织医护人员参加了院内的急救培训', '并未恢复夜诊', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后向学生发放资料。上述消息尚未得到证实', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放资料的消息尚未得到证实', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后向学生发放资料的志愿者培训班', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座并未收取报名费的消息未获校方证实', '并未举办讲座', 'refuted', [1]),
    ('举办讲座', '举办讲座后组织学生参加消防演练，校方表示并未收取报名费', '并未举办讲座', 'conflicting', [1, 0]),
    ('恢复夜诊', '恢复夜诊后向患者发放指南，院方表示并未提高挂号费', '并未恢复夜诊', 'conflicting', [1, 0]),
    ('恢复夜诊', '恢复夜诊并未改变原有收费标准', '并未恢复夜诊', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座并未收取报名费', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后组织学生参加了消防演练', '并未举办讲座', 'conflicting', [1, 0]),
    ('开设游泳课', '开设游泳课后组织学生参加了水上安全培训', '并未开设游泳课', 'conflicting', [1, 0]),
    ('恢复夜诊', '恢复夜诊并未得到落实', '已恢复夜诊', 'conflicting', [0, 1]),
    ('恢复夜诊', '恢复夜诊并未最终实现', '已恢复夜诊', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座后分发资料', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座现场掌声频频', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座并未获得校方正式证实', 'refuted', [0]),
    ('恢复夜诊', '恢复夜诊并未正式实施', '已经恢复夜诊', 'conflicting', [0, 1]),
    ('举办讲座', '举办讲座并未发生过', '已经举办讲座', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座后发放资料', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座后举行座谈', 'conflicting', [0, 1]),
    ('举办讲座', '没有举办讲座', '举办讲座并未获得官方证实', 'refuted', [0]),
    ('恢复夜诊', '恢复夜诊并未实现', '已经恢复夜诊', 'conflicting', [0, 1]),
    ('举办讲座', '举办讲座并未成真', '已经举办讲座', 'conflicting', [0, 1]),
    ('举办讲座', '举办讲座并未证实', '已经举办讲座', 'supported', [1]),
    ('举办讲座', '没有举办讲座', '举办讲座现场安全培训', 'refuted', [0]),
    ('举办讲座', '没有举办讲座', '举办讲座后公开了消息', 'conflicting', [0, 1]),
    ('举办讲座', '举办讲座后向学生发放了讲义。该消息已得到证实，校方否认曾向学生收取报名费', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后发放资料。该消息未获证实。校方随后确认讲座已举行', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后发放资料。该消息未获证实。校方随后证实讲座确已举办', '并未举办讲座', 'conflicting', [1, 0]),
    ('举办讲座', '举办讲座后发放资料。该消息未获证实。校方随后证实讲座已经举行，学校否认收费', '并未举办讲座', 'conflicting', [1, 0]),
])
def test_postposed_denial_preserves_independent_evidence(event, denial, positive, expected, indices):
    claim = '石桥大学' + event
    items = [
        EvidenceItem(
            title='公开信息', snippet='石桥大学' + snippet + '。', source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate([denial, positive])
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert [e.url for e in results[0].evidence] == [items[i].url for i in indices]
    assert results[0].confidence == 'medium'


@pytest.mark.parametrize('predicate', [
    '向学生收取报名费',
    '向学生收取',
    '向学生宣布举办讲座后收取报名费',
    '向学生宣布举办讲座后收取费用',
    '向学生宣布举办讲座后收取',
])
@pytest.mark.parametrize(('sources', 'expected', 'indices'), [
    (['{confirmed}。'], 'supported', [0]),
    (['{confirmed}，校方否认举办讲座。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座这一事实。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座这一事实。', '石桥大学并未举办讲座。'], 'refuted', [0, 1]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认举办讲座这一事实。'], 'refuted', [0, 1]),
    (['{confirmed}并否认举办讲座并否认收费。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座并否认收费。', '石桥大学并未举办讲座。'], 'refuted', [0, 1]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认举办讲座并否认收费。'], 'refuted', [0, 1]),
    (['{confirmed}并否认曾向学生收取报名费并否认举办讲座。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座及收取报名费。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座和发放讲义。'], 'refuted', [0]),
    (['{confirmed}并否认举办讲座等活动。'], 'refuted', [0]),
    (['{confirmed}并否认举行讲座筹备会并否认收费。'], 'supported', [0]),
    (['{confirmed}并否认讲座举行期间收费并否认举办讲座。'], 'refuted', [0]),
    (['{confirmed}并否认讲座已举行及收费。'], 'refuted', [0]),
    (['{confirmed}并否认讲座已举行及收费。', '石桥大学并未举办讲座。'], 'refuted', [0, 1]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认讲座已举行及收费。'], 'refuted', [0, 1]),
    (['{confirmed}并否认举行过讲座或收费。'], 'refuted', [0]),
    (['{confirmed}并否认讲座已经举行或收取费用。'], 'refuted', [0]),
    (['{confirmed}并否认讲座已举行并收费。'], 'refuted', [0]),
    (['{confirmed}并否认讲座已举行的消息。'], 'refuted', [0]),
    (['{confirmed}并否认举行讲座筹备会。'], 'supported', [0]),
    (['{confirmed}并否认举行讲座筹备会。', '石桥大学并未举办讲座。'], 'conflicting', [1, 0]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认举行讲座筹备会。'], 'conflicting', [0, 1]),
    (['{confirmed}并否认举办讲座筹备会。'], 'supported', [0]),
    (['{confirmed}并否认举行过讲座筹备会及收费。'], 'supported', [0]),
    (['{confirmed}并否认讲座举行的地点。'], 'supported', [0]),
    (['{confirmed}并否认讲座举行的地点。', '石桥大学并未举办讲座。'], 'conflicting', [1, 0]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认讲座举行的地点。'], 'conflicting', [0, 1]),
    (['{confirmed}并否认讲座举行期间收取报名费。'], 'supported', [0]),
    (['{confirmed}并否认讲座举行期间收取报名费。', '石桥大学并未举办讲座。'], 'conflicting', [1, 0]),
    (['石桥大学并未举办讲座。', '{confirmed}并否认讲座举行期间收取报名费。'], 'conflicting', [0, 1]),
    (['{confirmed}并否认举行讲座时收费。'], 'supported', [0]),
    (['{confirmed}并否认举办讲座后收取报名费。'], 'supported', [0]),
    (['{unconfirmed}。'], 'insufficient', []),
    (['石桥大学校方否认曾{predicate}。'], 'insufficient', []),
    (['{confirmed}。', '石桥大学并未举办讲座。'], 'conflicting', [1, 0]),
    (['石桥大学并未举办讲座。', '{confirmed}。'], 'conflicting', [0, 1]),
])
def test_collection_denial_preserves_event_evidence(predicate, sources, expected, indices):
    claim = '石桥大学举办讲座'
    report = f'{claim}后向学生发放了讲义。该消息{{status}}，校方否认曾{predicate}'
    confirmed = report.format(status='已得到证实')
    unconfirmed = report.format(status='未获证实')
    snippets = [source.format(confirmed=confirmed, unconfirmed=unconfirmed, predicate=predicate) for source in sources]
    items = [
        EvidenceItem(
            title='公开信息', snippet=snippet, source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate(snippets)
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    assert results[0].verdict == expected
    assert [e.url for e in results[0].evidence] == [items[i].url for i in indices]
    confidence = 'low' if expected == 'insufficient' else 'medium'
    if expected == 'refuted' and len(indices) == 2:
        confidence = 'high'
    assert results[0].confidence == confidence


@pytest.mark.parametrize('confirmation', [
    '清江大学随后证实讲座已举行',
    '清江大学随后证实讲座已经举行',
    '校方随后证实讲座已举行',
    '院方随后确认讲座已经举行',
])
@pytest.mark.parametrize(('suffix', 'confirmed'), [
    ('。', True),
    ('，但该消息未获证实。', False),
    ('，但该消息尚未核实。', False),
    ('，但该消息是假的。', False),
    ('，但另一场演出的消息未获证实。', True),
    ('，但校方尚未确认下周的演出安排。', True),
    ('，但该消息中提及的演出未获证实。', True),
    ('，但该消息所涉收费尚未核实。', True),
    ('，但该消息中提及的讲座未获证实。', False),
])
@pytest.mark.parametrize('source_order', [(0,), (0, 1), (1, 0)])
def test_adjacent_confirmation_after_unverified_report(confirmation, suffix, confirmed, source_order, request):
    if not confirmed and confirmation.startswith(("校方", "院方")):
        request.applymarker(pytest.mark.xfail(
            strict=True, raises=AssertionError, reason="主线的校方和院方确认路径会忽略转折后的消息限定",
        ))
    report = '清江大学举办讲座后向学生发放了讲义。上述消息尚未得到证实。'
    _check_lecture_evidence(report + confirmation + suffix, confirmed, source_order)


@pytest.mark.parametrize(('suffix', 'confirmed'), [
    pytest.param('，但该消息未获证实。', False, marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="主线直接陈述路径会忽略转折后的同消息限定",
    )),
    ('，但该消息中提及的演出未获证实。', True),
    ('，但该消息中提到的收费尚未核实。', True),
    pytest.param('，但该消息中提及的讲座未获证实。', False, marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="主线直接陈述路径会忽略转折后的同事件限定",
    )),
])
@pytest.mark.parametrize('source_order', [(0,), (0, 1), (1, 0)])
def test_direct_assertion_with_report_qualification(suffix, confirmed, source_order):
    _check_lecture_evidence('清江大学举办讲座' + suffix, confirmed, source_order)


@pytest.mark.parametrize('suffix', [
    '，且已通知学生，但该消息仍未得到证实。',
    '，但这条消息未获证实。',
    '，但该消息称全部内容尚未核实。',
    '，该消息中提及的这场活动尚未核实。',
    '，但该消息尚未核实，另有消息。',
])
@pytest.mark.parametrize('source_order', [(0,), (0, 1), (1, 0)])
def test_named_confirmation_checks_indirect_report_references(suffix, source_order):
    report = '清江大学举办讲座。上述消息尚未得到证实。清江大学随后证实讲座已举行'
    _check_lecture_evidence(report + suffix, False, source_order)


def _check_lecture_evidence(positive, confirmed, source_order):
    claim = '清江大学举办讲座'
    snippets = [positive, '清江大学并未举办讲座。']
    items = [
        EvidenceItem(
            title='公开信息', snippet=snippet, source_name='公开报道', source_tier='A',
            url=f'https://example.com/{index}', published_at='2026-01-02', relevance_reason='公开信息',
        )
        for index, snippet in enumerate(snippets)
    ]
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[items[i] for i in source_order]),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    if len(source_order) == 1:
        verdict, indices = ('supported', [0]) if confirmed else ('insufficient', [])
    else:
        verdict, indices = ('conflicting', [1, 0]) if confirmed else ('refuted', [1])
    assert results[0].verdict == verdict
    assert results[0].confidence == ('medium' if indices else 'low')
    assert [e.url for e in results[0].evidence] == [items[i].url for i in indices]


def test_supporting_report_with_sleep_duration_is_not_misclassified_as_refutation():
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="最近有个女网红脑出血死了真的假的",
        keywords=["女网红", "脑出血", "死亡"],
        input_type="question_only",
        raw_input="最近有个女网红脑出血死了真的假的？",
    )
    claims = [ClaimItem(claim="最近有个女网红脑出血死了真的假的。", claim_type="fact")]
    bundle = RetrievalBundle(
        query="最近有个女网红脑出血死了真的假的",
        matched_case_id="real_search",
        mode_hint="partial",
        provider_name="kimi",
        canonical_results=(
            _result(
                result_id="real-1",
                title="山西39岁网红“王炸姐”直播时突发脑干出血去世",
                snippet="极目新闻等媒体报道，王炸姐直播时突发剧烈头痛，送医后确认因脑干出血去世。",
                source_name="极目新闻",
                source_tier="A",
                published_at="2026-03-12T00:00:00+08:00",
                url="https://www.ctdsb.net/c1716_202603/2684118.html",
            ),
            _result(
                result_id="real-2",
                title="“王炸姐”葬礼举行 亲友证实其长期熬夜、曾出现头痛先兆",
                snippet="记者从葬礼现场获悉，她平日每天仅睡四五小时，医生提示长期熬夜易诱发脑出血。",
                source_name="光明网",
                source_tier="A",
                published_at="2026-03-13T00:00:00+08:00",
                url="https://www.gmw.cn/2026-03/13/content_1304373570.htm",
            ),
        ),
    )

    result = engine.evaluate_with_source(
        request=AnalyzeRequest(raw_input="最近有个女网红脑出血死了真的假的？", input_type="question"),
        event=event,
        claims=claims,
        retrieval_bundle=bundle,
    )

    assert result.claim_results[0].verdict == "supported"
    assert result.claim_results[0].confidence in {"medium", "high"}
    assert "复核依据：" in result.claim_results[0].notes


def test_named_claim_with_subject_mismatch_evidence_stays_insufficient():
    engine = VerdictEngine()
    event = NormalizedEvent(
        title="晨星生物回应裁员传闻",
        summary="市场出现晨星生物裁员40%的传闻。",
        keywords=["晨星生物", "裁员40%"],
        input_type="text_news",
        raw_input="晨星生物裁员40%是真的吗？",
    )
    claims = [ClaimItem(claim="晨星生物已经宣布裁员40%。", claim_type="fact")]
    evidence = [
        EvidenceItem(
            title="另一家公司回应裁员传闻",
            url="https://finance.example.com/other-company",
            source_name="财经周刊",
            published_at="2026-03-11T10:00:00+08:00",
            snippet="报道未确认与用户提问的是同一家公司，主体不一致。",
            relevance_reason="标题与裁员话题接近，但主体不一致。",
            source_tier="A",
        )
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="晨星生物裁员40%是真的吗？", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "insufficient"
    assert claim_result.evidence == []


def test_resolution_claim_with_unresolved_signals_returns_conflicting():
    engine = VerdictEngine()
    event = NormalizedEvent(
        title="北城区化工厂异味事件",
        summary="居民投诉夜间异味，生态环境局已进场核查。",
        keywords=["北城区化工厂", "异味", "核查"],
        input_type="text_news",
        raw_input="北城区化工厂异味问题已经彻底解决。",
    )
    claims = [ClaimItem(claim="北城区化工厂异味问题已经彻底解决。", claim_type="fact")]
    evidence = [
        EvidenceItem(
            title="区生态环境局通报已进场核查化工厂异味问题",
            url="https://env.example.cn/check-1",
            source_name="区生态环境局",
            published_at="2026-03-03T10:00:00+08:00",
            snippet="区生态环境局称已进场核查，后续将继续跟进异味投诉。",
            relevance_reason="官方信息表明事件仍在核查阶段。",
            source_tier="S",
        ),
        EvidenceItem(
            title="居民仍称夜间可以闻到刺激性异味",
            url="https://local.example.cn/smell-1",
            source_name="本地新闻",
            published_at="2026-03-05T08:00:00+08:00",
            snippet="多位居民表示异味持续，暂未看到完全恢复的公开结论。",
            relevance_reason="现场投诉显示问题尚未收口。",
            source_tier="A",
        ),
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="北城区化工厂异味问题已经彻底解决。", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "conflicting"
    assert claim_result.confidence == "medium"
    assert "未收口信号" in claim_result.notes


def _empty_live_bundle(provider_name: str = "kimi") -> RetrievalBundle:
    return RetrievalBundle(
        query="拼多多雄安买楼招5000研发",
        matched_case_id="real_search",
        mode_hint="safe",
        provider_name=provider_name,
        canonical_results=(),
    )


def test_empty_evidence_after_live_search_says_searched_but_not_found():
    # After P0 drops navigational junk, a live search can legitimately yield zero
    # evidence. The note must own that we searched and found nothing — not imply the
    # input was thin.
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="拼多多在雄安买了三栋楼招了5000研发人员",
        keywords=[],
        input_type="text_news",
        raw_input="拼多多在雄安买了三栋楼招了5000研发人员",
    )
    claims = [ClaimItem(claim="拼多多在雄安买了三栋楼招了5000研发人员。", claim_type="fact")]

    result = engine.evaluate_with_source(
        request=AnalyzeRequest(raw_input="拼多多在雄安买了三栋楼招了5000研发人员", input_type="text"),
        event=event,
        claims=claims,
        retrieval_bundle=_empty_live_bundle(),
    )

    claim_result = result.claim_results[0]
    assert claim_result.verdict == "insufficient"
    assert "已联网检索" in claim_result.notes
    assert "未找到" in claim_result.notes


def test_empty_evidence_without_live_search_keeps_generic_note():
    # No bundle (or mock/off provider) means we never really searched — the honest
    # "已联网检索" wording would be a lie, so keep the generic conservative note.
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="拼多多在雄安买了三栋楼招了5000研发人员",
        keywords=[],
        input_type="text_news",
        raw_input="拼多多在雄安买了三栋楼招了5000研发人员",
    )
    claims = [ClaimItem(claim="拼多多在雄安买了三栋楼招了5000研发人员。", claim_type="fact")]

    for bundle in (None, _empty_live_bundle(provider_name="mock")):
        result = engine.evaluate_with_source(
            request=AnalyzeRequest(raw_input="拼多多在雄安买了三栋楼招了5000研发人员", input_type="text"),
            event=event,
            claims=claims,
            retrieval_bundle=bundle,
        )
        claim_result = result.claim_results[0]
        assert claim_result.verdict == "insufficient"
        assert "已联网检索" not in claim_result.notes
        assert "缺少可核验的证据链" in claim_result.notes


# ---------------------------------------------------------------------------
# Quantitative conflict detection tests
# ---------------------------------------------------------------------------


def test_authoritative_quantitative_correction_refutes_exact_number():
    """An authoritative source explicitly correcting an exact number refutes it."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="拼多多在雄安招了6000人",
        keywords=["拼多多", "雄安"],
        input_type="text_news",
        raw_input="拼多多在雄安招了6000人",
    )
    claims = [ClaimItem(claim="拼多多在雄安招了6000人。", claim_type="fact")]
    evidence = [
        EvidenceItem(
            title="拼多多雄安研发中心招聘2000人",
            url="https://news.example.com/pdd-xiongan",
            source_name="财经日报",
            published_at="2026-03-10T10:00:00+08:00",
            snippet="拼多多雄安研发中心目前招聘规模为2000人，并非此前传闻数字。",
            relevance_reason="同一主题但数字不同。",
            source_tier="A",
        ),
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="拼多多在雄安招了6000人", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "refuted"


def test_quantitative_conflict_ignores_subject_mismatched_source():
    """A number from a different subject must not manufacture a conflict.

    Regression: a '美团裁员50%' claim was flipped to 'conflicting' by a
    'Meta 裁员20%' article. The subject gate already drops that article as
    off-topic, so its 20% must never be weighed against the claim's 50%."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="美团最近裁员了50%的产品",
        keywords=["美团", "裁员"],
        input_type="text_news",
        raw_input="美团最近裁员了50%的产品",
    )
    claims = [ClaimItem(claim="美团最近裁员了50%的产品。", claim_type="fact")]
    evidence = [
        EvidenceItem(
            title="AI抢饭碗!Meta被曝拟裁员20%:1.58万人面临失业",
            url="https://www.163.com/dy/article/meta-layoff.html",
            source_name="www.163.com",
            published_at="2026-07-26T19:44:00+08:00",
            snippet="Meta被曝拟裁员20%，约1.58万人面临失业。",
            relevance_reason="",
            source_tier="B",
        ),
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="美团最近裁员了50%的产品", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "insufficient"
    assert claim_result.verdict != "conflicting"


# ---------------------------------------------------------------------------
# Supported verdict with high-trust source tests
# ---------------------------------------------------------------------------


def test_supported_verdict_with_high_trust_source():
    """When evidence from a high-trust source (tier S/A) directly supports the
    claim, the verdict should be 'supported'."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="晨星生物裁员40%",
        keywords=["晨星生物", "裁员"],
        input_type="text_news",
        raw_input="晨星生物裁员40%",
    )
    claims = [ClaimItem(claim="晨星生物裁员40%。", claim_type="fact")]
    bundle = RetrievalBundle(
        query="晨星生物 裁员 40%",
        provider_name="kimi",
        canonical_results=(
            SearchResult(
                case_id="test",
                query="晨星生物 裁员 40%",
                result_id="r1",
                title="晨星生物宣布裁员40%",
                url="https://news.example.com/chenxing",
                source_name="财经日报",
                published_at="2026-03-12T10:00:00+08:00",
                snippet="晨星生物公司今日宣布裁员40%，涉及多个部门。",
                source_tier="S",
            ),
            SearchResult(
                case_id="test",
                query="晨星生物 裁员 40%",
                result_id="r2",
                title="晨星生物大规模裁员已证实",
                url="https://news.example.com/chenxing-2",
                source_name="人民网",
                published_at="2026-03-13T10:00:00+08:00",
                snippet="多家媒体证实晨星生物确实裁员40%，员工已收到通知。",
                source_tier="A",
            ),
        ),
    )

    result = engine.evaluate_with_source(
        request=AnalyzeRequest(raw_input="晨星生物裁员40%", input_type="text"),
        event=event,
        claims=claims,
        retrieval_bundle=bundle,
    )

    assert result.claim_results[0].verdict == "supported"
    assert result.claim_results[0].confidence in {"high", "medium"}


# ---------------------------------------------------------------------------
# Refuted verdict tests
# ---------------------------------------------------------------------------


def test_refuted_verdict_with_negation_evidence():
    """When high-trust evidence contains negation markers against the claim,
    the verdict should be 'refuted'."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="滨海地铁明天全线停运",
        keywords=["滨海地铁", "停运"],
        input_type="text_news",
        raw_input="滨海地铁明天全线停运",
    )
    claims = [ClaimItem(claim="滨海地铁明天全线停运。", claim_type="fact")]
    evidence = [
        EvidenceItem(
            title="滨海地铁辟谣全线停运传闻",
            url="https://metro.example.cn/notice",
            source_name="滨海地铁官方",
            published_at="2026-03-10T20:00:00+08:00",
            snippet="滨海地铁运营公司辟谣称全线停运系谣言，目前所有线路正常运行。",
            relevance_reason="官方辟谣。",
            source_tier="S",
        ),
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="滨海地铁明天全线停运", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "refuted"
    assert claim_result.confidence in {"high", "medium"}


# ---------------------------------------------------------------------------
# Insufficient verdict (no matching evidence) tests
# ---------------------------------------------------------------------------


def test_insufficient_verdict_no_matching_evidence():
    """When no evidence matches the claim, the verdict should be 'insufficient'."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="某公司计划迁址西安",
        keywords=["某公司", "迁址"],
        input_type="text_news",
        raw_input="某公司计划迁址西安",
    )
    claims = [ClaimItem(claim="某公司计划迁址西安。", claim_type="fact")]
    # Evidence on a completely unrelated topic
    evidence = [
        EvidenceItem(
            title="上海房价最新数据",
            url="https://housing.example.com/data",
            source_name="住房数据中心",
            published_at="2026-03-01T08:00:00+08:00",
            snippet="2026年上海住宅均价小幅波动，整体平稳。",
            relevance_reason="不相关。",
            source_tier="A",
        ),
    ]

    result = engine.evaluate(
        request=AnalyzeRequest(raw_input="某公司计划迁址西安", input_type="text", mock_evidence=evidence),
        event=event,
        claims=claims,
    )

    claim_result = result[0][0]
    assert claim_result.verdict == "insufficient"


# ---------------------------------------------------------------------------
# coarse_truth_probability mapping tests
# ---------------------------------------------------------------------------


def test_coarse_truth_probability_supported_high():
    """supported/high should map to 90."""
    from backend.app.services.verdict_engine import coarse_truth_probability

    probability, basis = coarse_truth_probability("supported", "high")
    assert probability == 90.0
    assert basis == "evidence"


def test_coarse_truth_probability_refuted_high():
    """refuted/high should map to 10."""
    from backend.app.services.verdict_engine import coarse_truth_probability

    probability, basis = coarse_truth_probability("refuted", "high")
    assert probability == 10.0
    assert basis == "evidence"


def test_coarse_truth_probability_insufficient():
    """insufficient should map to 50 with prior basis."""
    from backend.app.services.verdict_engine import coarse_truth_probability

    probability, basis = coarse_truth_probability("insufficient", "low")
    assert probability == 50.0
    assert basis == "prior"


# ---------------------------------------------------------------------------
# Non-fact claims get insufficient with appropriate notes
# ---------------------------------------------------------------------------


def test_non_fact_claims_get_insufficient():
    """Opinion, prediction, and unverifiable claims should always get
    'insufficient' verdict with appropriate notes."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="某事件讨论",
        keywords=[],
        input_type="text_news",
        raw_input="某事件讨论",
    )

    test_cases = [
        ("opinion", "这次公司明显在甩锅。", "评价性说法"),
        ("prediction", "预计该公司明年会继续裁员。", "未来判断"),
        ("unverifiable", "据内部员工透露有问题。", "公开资料难以直接核验"),
    ]

    for claim_type, claim_text, expected_note_fragment in test_cases:
        claims = [ClaimItem(claim=claim_text, claim_type=claim_type)]
        bundle = RetrievalBundle(
            query="test",
            provider_name="kimi",
            canonical_results=(
                SearchResult(
                    case_id="test",
                    query="test",
                    result_id="r1",
                    title="相关报道",
                    url="https://example.com/article",
                    source_name="某新闻",
                    published_at="2026-03-10T10:00:00+08:00",
                    snippet="相关内容报道。",
                    source_tier="A",
                ),
            ),
        )

        result = engine.evaluate_with_source(
            request=AnalyzeRequest(raw_input="某事件讨论", input_type="text"),
            event=event,
            claims=claims,
            retrieval_bundle=bundle,
        )

        assert result.claim_results[0].verdict == "insufficient", f"Failed for {claim_type}"
        assert result.claim_results[0].confidence == "low", f"Failed for {claim_type}"
        assert expected_note_fragment in result.claim_results[0].notes, (
            f"Failed for {claim_type}: expected '{expected_note_fragment}' in '{result.claim_results[0].notes}'"
        )


# ---------------------------------------------------------------------------
# Time-sensitive recency ordering of surfaced evidence
# ---------------------------------------------------------------------------


def _supporting_item(*, title: str, published_at: str | None, tier: str = "A") -> EvidenceItem:
    return EvidenceItem(
        title=title,
        url=f"https://news.example.com/{published_at}/{title}",
        source_name="财经日报",
        published_at=published_at,
        snippet=title,
        relevance_reason="直接相关。",
        source_tier=tier,
    )


def _refuting_item(*, title: str, published_at: str, tier: str = "A") -> EvidenceItem:
    return EvidenceItem(
        title=title,
        url=f"https://factcheck.example.com/{title}",
        source_name="官方核查",
        published_at=published_at,
        snippet="官方辟谣称相关消息不实，线路正常运行。",
        relevance_reason="直接相关的否定证据。",
        source_tier=tier,
    )


@pytest.mark.parametrize(('snippet', 'verdict'), [
    ('青松大学停课。', 'supported'), ('青松大学并未停课。', 'refuted'),
    ('青松公司招聘400人。', 'supported'),
])
def test_repeated_url_does_not_raise_confidence(snippet, verdict):
    claim = snippet.replace('并未', '').rstrip('。')
    item = _supporting_item(title='公开信息', published_at='2026-03-01').model_copy(update={'snippet': snippet})
    duplicate = item.model_copy(update={'title': '报道', 'published_at': '2026-03-02'})
    other = duplicate.model_copy(update={'url': 'https://example.com/independent'})
    for sources, confidence, urls in [
        ([item, duplicate], 'medium', [item.url]),
        ([item, duplicate, other], 'high', [item.url, other.url]),
    ]:
        result = VerdictEngine().evaluate(
            request=AnalyzeRequest(raw_input=claim, mock_evidence=sources),
            event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
            claims=[ClaimItem(claim=claim, claim_type='fact')],
        )[0][0]
        assert (result.verdict, result.confidence) == (verdict, confidence)
        assert [e.url for e in result.evidence] == urls


def test_time_sensitive_claim_surfaces_newest_supporting_evidence_first():
    """A claim asserting a *current* state ('最新…') should reorder the surfaced
    evidence newest-first, so the top-2 shown reflect the latest reporting rather
    than retrieval order. Ordering only — the verdict is unaffected."""
    engine = VerdictEngine()
    # Deliberately out of chronological order; older item comes first in the pool.
    pool = [
        _supporting_item(title="晨星生物最新裁员40%", published_at="2026-03-01T10:00:00+08:00"),
        _supporting_item(title="晨星生物最新裁员40%", published_at="2026-03-20T10:00:00+08:00"),
        _supporting_item(title="晨星生物最新裁员40%", published_at="2026-03-10T10:00:00+08:00"),
    ]

    verdict, _confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="晨星生物最新裁员40%。",
        evidence_pool=pool,
        subject_anchors=["晨星生物"],
    )

    assert verdict == "supported"
    surfaced_dates = [item.published_at for item in selected]
    assert surfaced_dates == [
        "2026-03-20T10:00:00+08:00",
        "2026-03-10T10:00:00+08:00",
    ]


def test_time_sensitive_claim_keeps_source_tier_ahead_of_recency():
    engine = VerdictEngine()
    pool = [
        _supporting_item(
            title="晨星生物最新裁员40%：权威旧报",
            published_at="2026-03-01T10:00:00+08:00",
            tier="A",
        ),
        _supporting_item(
            title="晨星生物最新裁员40%：较新转载",
            published_at="2026-03-20T10:00:00+08:00",
            tier="B",
        ),
        _supporting_item(
            title="晨星生物最新裁员40%：权威新报",
            published_at="2026-03-10T10:00:00+08:00",
            tier="A",
        ),
    ]

    verdict, _confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="晨星生物最新裁员40%。",
        evidence_pool=pool,
        subject_anchors=["晨星生物"],
    )

    assert verdict == "supported"
    assert [(item.source_tier, item.published_at) for item in selected] == [
        ("A", "2026-03-10T10:00:00+08:00"),
        ("A", "2026-03-01T10:00:00+08:00"),
    ]


def test_time_sensitive_claim_handles_date_only_timezone_and_invalid_dates():
    engine = VerdictEngine()
    pool = [
        _supporting_item(title="晨星生物最新裁员40%：纯日期", published_at="2026-03-20"),
        _supporting_item(
            title="晨星生物最新裁员40%：跨时区",
            published_at="2026-03-19T17:00:00+00:00",
        ),
        _supporting_item(title="晨星生物最新裁员40%：日期无效", published_at="not-a-date"),
    ]

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="晨星生物最新裁员40%。",
        evidence_pool=pool,
        subject_anchors=["晨星生物"],
    )

    assert (verdict, confidence) == ("supported", "high")
    assert [item.published_at for item in selected] == [
        "2026-03-19T17:00:00+00:00",
        "2026-03-20",
    ]


def test_time_sensitive_refuting_evidence_surfaces_newest_first():
    engine = VerdictEngine()
    pool = [
        _refuting_item(title="滨海地铁辟谣全线停运传闻：旧", published_at="2026-03-01T10:00:00+08:00"),
        _refuting_item(title="滨海地铁辟谣全线停运传闻：新", published_at="2026-03-20T10:00:00+08:00"),
        _refuting_item(title="滨海地铁辟谣全线停运传闻：中", published_at="2026-03-10T10:00:00+08:00"),
    ]

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="滨海地铁目前已经全线停运。",
        evidence_pool=pool,
        subject_anchors=["滨海地铁"],
    )

    assert (verdict, confidence) == ("refuted", "high")
    assert [item.published_at for item in selected] == [
        "2026-03-20T10:00:00+08:00",
        "2026-03-10T10:00:00+08:00",
    ]


def test_time_sensitive_claim_preserves_order_when_rank_keys_match():
    engine = VerdictEngine()
    pool = [
        _supporting_item(title=f"晨星生物最新裁员40%：来源{index}", published_at="2026-03-20", tier="A")
        for index in range(3)
    ]

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="晨星生物最新裁员40%。",
        evidence_pool=pool,
        subject_anchors=["晨星生物"],
    )

    assert (verdict, confidence) == ("supported", "high")
    assert [item.title for item in selected] == [
        "晨星生物最新裁员40%：来源0",
        "晨星生物最新裁员40%：来源1",
    ]


def test_non_time_sensitive_claim_preserves_retrieval_order():
    """Without a recency marker the stance list is left in retrieval order, so the
    recency sort does not silently reorder every claim's evidence."""
    engine = VerdictEngine()
    pool = [
        _supporting_item(title="晨星生物裁员40%", published_at="2026-03-01T10:00:00+08:00"),
        _supporting_item(title="晨星生物裁员40%", published_at="2026-03-20T10:00:00+08:00"),
    ]

    _verdict, _confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="晨星生物裁员40%。",
        evidence_pool=pool,
        subject_anchors=["晨星生物"],
    )

    surfaced_dates = [item.published_at for item in selected]
    assert surfaced_dates == [
        "2026-03-01T10:00:00+08:00",
        "2026-03-20T10:00:00+08:00",
    ]


def test_incidental_date_number_does_not_create_quantitative_conflict():
    engine = VerdictEngine()
    pool = [
        EvidenceItem(
            title="美团回应裁员80%传言：不属实",
            url="https://news.example.com/meituan-response",
            source_name="财经日报",
            published_at="2026-12-03",
            snippet="针对裁员80%的消息，美团12月回应称该说法不实。",
            relevance_reason="直接回应传言。",
            source_tier="A",
        )
    ]

    verdict, confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="美团裁员80%",
        evidence_pool=pool,
        subject_anchors=["美团"],
    )

    assert (verdict, confidence) == ("refuted", "medium")


def test_refutation_phrases_reverse_positive_claim():
    engine = VerdictEngine()
    for phrase in ("物理上不可能", "实为气象气球", "并非该公司", "暂无相关安排"):
        evidence = EvidenceItem(
            title=f"官方核查：{phrase}",
            url=f"https://fact.example/{len(phrase)}",
            source_name="官方核查",
            published_at="2026-08-20",
            snippet=f"飞行滑板车传言{phrase}。",
            relevance_reason="直接核查。",
            source_tier="S",
        )
        verdict, confidence, _notes, _selected = engine._evaluate_fact_claim(
            claim_text="存在可载人飞行的滑板车",
            evidence_pool=[evidence],
            subject_anchors=[],
        )
        assert (verdict, confidence) == ("refuted", "high"), phrase


def test_explicit_new_policy_supersedes_old_supporting_policy():
    engine = VerdictEngine()
    pool = [
        EvidenceItem(
            title="海州市2024年购房资格政策",
            url="https://gov.example/old",
            source_name="海州市政府",
            published_at="2024-03-01",
            snippet="非本地户籍购房仍需购房资格。",
            relevance_reason="旧政策。",
            source_tier="S",
        ),
        EvidenceItem(
            title="海州市全面取消购房资格限制",
            url="https://gov.example/new",
            source_name="海州市政府",
            published_at="2026-08-01",
            snippet="自2026年8月1日起不再审核购房资格。",
            relevance_reason="新政策。",
            source_tier="S",
        ),
    ]

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="海州市目前购房仍需要购房资格",
        evidence_pool=pool,
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("refuted", "high")
    assert selected[0].url == "https://gov.example/new"


def test_current_state_claim_with_only_undated_evidence_is_insufficient():
    engine = VerdictEngine()
    pool = [
        EvidenceItem(
            title="青山市博物馆参观须知",
            url="https://museum.example/visit",
            source_name="青山市博物馆",
            published_at="",
            snippet="开放时间为周二至周日，周一闭馆。",
            relevance_reason="官网说明。",
            source_tier="S",
        )
    ]

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="青山市博物馆目前每周一闭馆",
        evidence_pool=pool,
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("insufficient", "low")
    assert selected == pool


def test_opening_hours_do_not_support_free_admission_claim():
    engine = VerdictEngine()
    hours = EvidenceItem(
        title="明泉市博物馆公布开放时间",
        url="https://museum.example/mingquan/hours",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆每周二至周日上午九点至下午五点开放，每周一闭馆。",
        relevance_reason="官网开放时间说明。",
        source_tier="S",
    )

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆每周三免票",
        evidence_pool=[hours],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("insufficient", "low")
    assert selected == [hours]


def test_free_admission_requires_pricing_in_same_segment():
    engine = VerdictEngine()
    evidence = EvidenceItem(
        title="明泉市博物馆公布开放时间",
        url="https://museum.example/mingquan/notice",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆每周三开放。馆内讲座免费。",
        relevance_reason="官网参观说明。",
        source_tier="S",
    )

    verdict, confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆每周三免票",
        evidence_pool=[evidence],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("insufficient", "low")


def test_other_free_service_does_not_require_admission_price_evidence():
    engine = VerdictEngine()
    evidence = EvidenceItem(
        title="明泉市博物馆免费停车公告",
        url="https://museum.example/mingquan/parking",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆提供免费停车服务。",
        relevance_reason="官网停车公告。",
        source_tier="S",
    )

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆提供免费停车服务",
        evidence_pool=[evidence],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("supported", "high")
    assert selected == [evidence]


def test_paid_admission_refutes_free_admission_claim():
    engine = VerdictEngine()
    evidence = EvidenceItem(
        title="明泉市博物馆周三门票收费公告",
        url="https://museum.example/mingquan/tickets",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆周三门票收费，不免票。",
        relevance_reason="官网门票公告。",
        source_tier="S",
    )

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆每周三免票",
        evidence_pool=[evidence],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("refuted", "high")
    assert selected == [evidence]


def test_free_admission_notice_with_unrelated_negation_still_supports():
    engine = VerdictEngine()
    evidence = EvidenceItem(
        title="明泉市博物馆周三免票公告",
        url="https://museum.example/mingquan/free",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆每周三免票，周一不开放。",
        relevance_reason="官网门票公告。",
        source_tier="S",
    )

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆每周三免票",
        evidence_pool=[evidence],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("supported", "high")
    assert selected == [evidence]


def test_explicit_free_admission_remains_supported():
    engine = VerdictEngine()
    evidence = EvidenceItem(
        title="明泉市博物馆周三免票公告",
        url="https://museum.example/mingquan/free",
        source_name="明泉市博物馆",
        published_at="2026-08-08",
        snippet="明泉市博物馆每周三免票开放。",
        relevance_reason="官网免票公告。",
        source_tier="S",
    )

    verdict, confidence, _notes, selected = engine._evaluate_fact_claim(
        claim_text="明泉市博物馆每周三免票",
        evidence_pool=[evidence],
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("supported", "high")
    assert selected == [evidence]


def test_incidental_supersession_characters_do_not_override_conflict():
    engine = VerdictEngine()
    pool = [
        EvidenceItem(
            title="海州市政府否认仍需购房资格",
            url="https://gov.example/refute",
            source_name="海州市政府",
            published_at="2026-01-01",
            snippet="海州市政府否认目前仍需购房资格。",
            relevance_reason="直接否认。",
            source_tier="S",
        ),
        EvidenceItem(
            title="房企自称海州市仍需购房资格",
            url="https://news.example/support",
            source_name="财经日报",
            published_at="2026-02-01",
            snippet="一家房企自称海州市购房仍需资格。",
            relevance_reason="相反说法。",
            source_tier="S",
        ),
    ]

    verdict, _confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="海州市目前购房仍需要购房资格",
        evidence_pool=pool,
        subject_anchors=[],
    )

    assert verdict == "conflicting"


def test_equal_date_supersession_evidence_remains_conflicting():
    engine = VerdictEngine()
    pool = [
        _supporting_item(title="海州市目前仍需购房资格", published_at="2026-02-01", tier="S"),
        _refuting_item(title="海州市新规不再审核购房资格", published_at="2026-02-01", tier="S"),
    ]

    verdict, _confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="海州市目前仍需购房资格",
        evidence_pool=pool,
        subject_anchors=[],
    )

    assert verdict == "conflicting"


def test_non_time_sensitive_claim_accepts_undated_authoritative_evidence():
    engine = VerdictEngine()
    pool = [_supporting_item(title="水在标准大气压下沸点为100摄氏度", published_at="", tier="S")]

    verdict, confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="水在标准大气压下沸点为100摄氏度",
        evidence_pool=pool,
        subject_anchors=[],
    )

    assert (verdict, confidence) == ("supported", "high")


def test_entity_named_only_in_source_name_still_supports_claim():
    """Co-reference: the full entity name lives in source_name ('中国科学技术大学')
    while the body uses an abbreviation ('中科大'). The support classifier must see
    the source_name via anchor_context, or evidence lands in `relevant` and the
    claim collapses to insufficient despite an authoritative on-topic source."""
    engine = VerdictEngine()
    event = NormalizedEvent(
        summary="中国科学技术大学新增人工智能学院",
        input_type="text_news",
        raw_input="中国科学技术大学新增人工智能学院",
    )
    item = EvidenceItem(
        title="中科大成立人工智能学院",
        url="https://ustc.edu/ai",
        source_name="中国科学技术大学",
        published_at="2026-08-20",
        snippet="中科大正式成立人工智能学院，首批招生今年秋季启动。",
        relevance_reason="直接相关。",
        source_tier="S",
    )
    anchors = engine._subject_anchors_for_claim(
        claim_text="中国科学技术大学新增人工智能学院", event=event
    )
    verdict, _confidence, _notes, _selected = engine._evaluate_fact_claim(
        claim_text="中国科学技术大学新增人工智能学院",
        evidence_pool=[item],
        subject_anchors=anchors,
    )

    assert verdict == "supported"


def test_entity_action_claim_does_not_over_extract_whole_claim_as_anchor():
    """ENTITY_PATTERN must stop at the first entity suffix, not run greedily to the
    last. '中国科学技术大学新增人工智能学院' has two suffixes (大学, 学院); a greedy match
    collapsed the whole claim into one anchor that no evidence could satisfy."""
    from backend.app.services.entity_anchor import extract_subject_anchors

    anchors = extract_subject_anchors("中国科学技术大学新增人工智能学院")

    assert "中国科学技术大学" in anchors
    assert "中国科学技术大学新增人工智能学院" not in anchors


def _evaluate_forced_current_verdict(monkeypatch, *, claim, published_at="", snippet="周一闭馆，周二至周日开放。",
                                     body="", verdict="supported", claim_type="fact"):
    source = _result(result_id="date-source", title="青山市博物馆参观须知", snippet=snippet,
                     source_name="青山市博物馆", source_tier="S", published_at=published_at,
                     url="https://museum.example/notice")
    evidence = source.to_evidence(relevance_reason="原文依据")
    forced = ClaimResult(claim=claim, claim_type=claim_type, verdict=verdict, confidence="high",
                         notes="模型强判", evidence=[evidence], truth_probability=90,
                         probability_basis="evidence")
    monkeypatch.setattr("backend.app.services.verdict_engine.llm_judge_claims", lambda *a, **kw: [forced])

    def annotate(results, **kwargs):
        return [item.model_copy(update={"correction": {"original": claim, "actual": "模型纠错", "source": evidence.url}})
                for item in results]

    monkeypatch.setattr("backend.app.services.verdict_engine.annotate_claim_corrections", annotate)
    monkeypatch.setattr("backend.app.services.verdict_engine.fetch_page_snippets", lambda *a: {source.result_id: body})
    result = VerdictEngine().evaluate_with_source(
        request=AnalyzeRequest(raw_input=claim),
        event=NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"),
        claims=[ClaimItem(claim=claim, claim_type=claim_type)],
        retrieval_bundle=RetrievalBundle(query=claim, canonical_results=(source,)),
    ).claim_results[0]
    return result, evidence


@pytest.mark.parametrize("current", ["目前", "现在", "当前", "今天", "今日", "本周", "本月", "今年"])
@pytest.mark.parametrize("verdict", ["supported", "refuted", "conflicting"])
def test_final_current_service_date_guard_survives_llm_and_correction(monkeypatch, current, verdict):
    result, evidence = _evaluate_forced_current_verdict(
        monkeypatch, claim=f"青山市博物馆{current}周一闭馆", verdict=verdict)
    assert (result.verdict, result.confidence) == ("insufficient", "low")
    assert result.evidence == [evidence]
    assert result.correction is None
    assert result.truth_probability is None and result.probability_basis is None
    assert [gap.dimension for gap in result.evidence_gaps] == ["time"]
    assert result.evidence_gaps[0].suggested_queries
    assert "时间证据缺口" in result.notes


@pytest.mark.parametrize("published_at,snippet", [
    ("not-a-date", "周一闭馆。"),
    ("2026-02-30", "周一闭馆。"),
    ("", "2026年2月30日起周一闭馆。"),
    ("", "今年周一闭馆。"),
])
def test_invalid_or_relative_evidence_dates_cannot_anchor_current_service(monkeypatch, published_at, snippet):
    result, _ = _evaluate_forced_current_verdict(
        monkeypatch, claim="青山市博物馆目前周一闭馆", published_at=published_at, snippet=snippet)
    assert result.verdict == "insufficient"
    assert [gap.dimension for gap in result.evidence_gaps] == ["time"]


@pytest.mark.parametrize("published_at,snippet,body", [
    ("2026-09-01", "周一闭馆。", ""),
    ("1999-01-01", "周一闭馆。", ""),
    ("2026-09-01T10:30:00+08:00", "周一闭馆。", ""),
    ("", "2026年9月1日起周一闭馆。", ""),
    ("", "自2026-09-01起周一闭馆。", ""),
    ("", "周一闭馆。", "2026年9月1日起执行每周一闭馆安排。"),
])
def test_current_service_guard_leaves_dated_applicability_to_judge(monkeypatch, published_at, snippet, body):
    result, evidence = _evaluate_forced_current_verdict(
        monkeypatch, claim="青山市博物馆目前周一闭馆", published_at=published_at, snippet=snippet, body=body)
    assert (result.verdict, result.confidence) == ("supported", "high")
    assert result.evidence == [evidence]
    assert not result.evidence_gaps


@pytest.mark.parametrize("claim", [
    "水在标准大气压下沸点为100摄氏度", "目前水在标准大气压下沸点为100摄氏度",
    "青山市博物馆在1999年成立", "青山市博物馆已经宣布周一闭馆", "青山市博物馆正式开馆",
])
def test_current_service_guard_does_not_generalize_to_static_or_nonrelative_claims(monkeypatch, claim):
    result, _ = _evaluate_forced_current_verdict(monkeypatch, claim=claim, snippet=claim)
    assert result.verdict == "supported"
    assert not result.evidence_gaps


def test_current_service_date_gap_is_added_after_other_property_gaps(monkeypatch):
    result, _ = _evaluate_forced_current_verdict(
        monkeypatch, claim="青山市博物馆目前门票免费", snippet="周一闭馆。")
    assert result.verdict == "insufficient"
    assert {gap.dimension for gap in result.evidence_gaps} == {"price", "time"}


@pytest.mark.parametrize("claim_type", ["opinion", "prediction", "unverifiable"])
def test_current_service_date_guard_does_not_reclassify_nonfacts(monkeypatch, claim_type):
    result, _ = _evaluate_forced_current_verdict(
        monkeypatch, claim="青山市博物馆今天闭馆", claim_type=claim_type)
    assert not result.evidence_gaps
