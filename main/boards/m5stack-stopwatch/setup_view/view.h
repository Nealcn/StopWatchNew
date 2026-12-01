/*
 * SPDX-FileCopyrightText: 2026 M5Stack Technology CO LTD
 *
 * SPDX-License-Identifier: MIT
 */
#pragma once
#include <smooth_lvgl.hpp>
#include <uitk/short_namespace.hpp>
#include <string_view>
#include <memory>
#include <vector>

namespace view {

class SelectMenuPage {
public:
    struct MenuItem {
        std::string label;
        std::function<void()> onClick;
        std::string value;                          // 右侧初始值；为空时显示 ">"
        std::function<std::string()> valueProvider; // 点击后刷新右侧显示（可选）
    };

    struct MenuSection {
        std::string title;
        std::vector<MenuItem> items;
    };

    SelectMenuPage(std::vector<MenuSection> sections);

    void update();

private:
    std::vector<MenuSection> _sections;
    std::unique_ptr<uitk::lvgl_cpp::Container> _backdrop;  // 全屏黑色背景
    std::unique_ptr<uitk::lvgl_cpp::Container> _pannel;    // 滚动视口
    std::vector<std::unique_ptr<uitk::lvgl_cpp::Label>> _labels;
    std::vector<std::unique_ptr<uitk::lvgl_cpp::Label>> _value_labels;
    std::vector<std::unique_ptr<uitk::lvgl_cpp::Button>> _buttons;
    int _pending_section_index = -1;
    int _pending_item_index    = -1;

    void create_selection_label(int y, std::string_view text);
    void create_item_button(int y, const MenuItem& item, int section_idx, int item_idx);
};

}  // namespace view
