/*
 * SPDX-FileCopyrightText: 2026 M5Stack Technology CO LTD
 *
 * SPDX-License-Identifier: MIT
 */
#include "view.h"
#include <assets/assets.h>
#include "ui_font.h"

using namespace view;
using namespace uitk::lvgl_cpp;

namespace {
constexpr int kScreenSize   = 466;
constexpr int kViewportW    = 340;
constexpr int kViewportH    = 350;
constexpr int kRowW         = 300;
constexpr int kRowH         = 60;
constexpr int kRowGap       = 2;
constexpr int kRowRadius    = 30;
constexpr int kHeaderH      = 18;
constexpr int kSectionGap   = 8;
constexpr int kBottomPad    = 24;
constexpr uint32_t kRowBg   = 0x1C1C1E;
constexpr uint32_t kTextDim = 0x9AA5B5;
constexpr uint32_t kTextMute = 0x6B7686;
}  // namespace

SelectMenuPage::SelectMenuPage(std::vector<MenuSection> sections) : _sections(std::move(sections))
{
    // 全屏黑色背景（设置页盖住表情脸/HUD）
    _backdrop = std::make_unique<Container>(lv_screen_active());
    _backdrop->setSize(kScreenSize, kScreenSize);
    _backdrop->align(LV_ALIGN_CENTER, 0, 0);
    _backdrop->setBgColor(lv_color_black());
    _backdrop->setBgOpa(LV_OPA_COVER);
    _backdrop->setBorderWidth(0);
    _backdrop->setRadius(0);
    _backdrop->setPaddingAll(0);
    _backdrop->removeFlag(LV_OBJ_FLAG_SCROLLABLE);

    // 滚动视口：340x350，内容不会进入圆屏上下裁切区
    _pannel = std::make_unique<Container>(lv_screen_active());
    _pannel->setSize(kViewportW, kViewportH);
    _pannel->align(LV_ALIGN_CENTER, 0, 10);
    _pannel->setBgOpa(LV_OPA_TRANSP);
    _pannel->setBorderWidth(0);
    _pannel->setRadius(0);
    _pannel->setPaddingAll(0);
    _pannel->setScrollDir(LV_DIR_VER);
    _pannel->setScrollbarMode(LV_SCROLLBAR_MODE_OFF);
    _pannel->removeFlag(LV_OBJ_FLAG_SCROLL_ELASTIC);

    int cursor_y = 0;

    for (int i = 0; i < _sections.size(); ++i) {
        const auto& section = _sections[i];
        create_selection_label(cursor_y, section.title);
        cursor_y += kHeaderH;

        for (int j = 0; j < section.items.size(); ++j) {
            const auto& item = section.items[j];
            create_item_button(cursor_y, item, i, j);
            cursor_y += kRowH + kRowGap;
        }
        cursor_y += kSectionGap;
    }
    cursor_y += kBottomPad;
    (void)cursor_y;
}

void SelectMenuPage::update()
{
    if (_pending_section_index < 0 || _pending_item_index < 0) {
        return;
    }

    const int section_idx = _pending_section_index;
    const int item_idx    = _pending_item_index;
    _pending_section_index = -1;
    _pending_item_index    = -1;

    if (section_idx >= (int)_sections.size()) {
        return;
    }
    auto& section = _sections[section_idx];
    if (item_idx >= (int)section.items.size()) {
        return;
    }

    // 先拷贝回调：onClick 可能打开子页面或重建/销毁菜单
    auto onClick       = section.items[item_idx].onClick;
    auto valueProvider = section.items[item_idx].valueProvider;

    if (onClick) {
        onClick();
    }

    // 开关类项在点击后立即刷新右侧值（无需退出重进设置）
    if (valueProvider) {
        int flat = 0;
        for (int s = 0; s < section_idx; ++s) {
            flat += (int)_sections[s].items.size();
        }
        flat += item_idx;
        if (flat < (int)_value_labels.size()) {
            _value_labels[flat]->setText(valueProvider());
        }
    }
}

void SelectMenuPage::create_selection_label(int y, std::string_view text)
{
    auto label = std::make_unique<uitk::lvgl_cpp::Label>(*_pannel);
    label->setText(text);
    label->setTextFont(&lv_font_montserrat_14);
    label->setTextColor(lv_color_hex(kTextMute));
    label->align(LV_ALIGN_TOP_LEFT, 20, y);
    _labels.push_back(std::move(label));
}

void SelectMenuPage::create_item_button(int y, const MenuItem& item, int section_idx, int item_idx)
{
    auto btn = std::make_unique<uitk::lvgl_cpp::Button>(*_pannel);
    btn->setSize(kRowW, kRowH);
    btn->align(LV_ALIGN_TOP_MID, 0, y);
    btn->setBgColor(lv_color_hex(kRowBg));
    btn->setBorderWidth(0);
    btn->setShadowWidth(0);
    btn->setRadius(kRowRadius);

    btn->label().setText(item.label);
    btn->label().setTextFont(GetTextFont());
    btn->label().setTextColor(lv_color_hex(0xFFFFFF));
    btn->label().align(LV_ALIGN_LEFT_MID, 20, 0);
    btn->label().setWidth(176);
    btn->label().setTextAlign(LV_TEXT_ALIGN_LEFT);
    btn->label().setLongMode(LV_LABEL_LONG_MODE_DOTS);

    // 右侧当前值 / 动作箭头
    auto value = std::make_unique<uitk::lvgl_cpp::Label>(btn->get());
    value->setText(item.value.empty() ? ">" : item.value.c_str());
    value->setTextFont(&lv_font_montserrat_14);
    value->setTextColor(lv_color_hex(item.value.empty() ? kTextMute : kTextDim));
    value->align(LV_ALIGN_RIGHT_MID, -20, 0);
    _value_labels.push_back(std::move(value));

    if (item.onClick) {
        btn->onClick().connect([this, section_idx, item_idx]() {
            _pending_section_index = section_idx;
            _pending_item_index    = item_idx;
        });
    }
    _buttons.push_back(std::move(btn));
}
