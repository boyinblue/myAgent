import SwiftUI
import WidgetKit

/// myAgent 위젯 묶음 — 1) 가상 사무실  2) 추천 사진
@main
struct MyAgentPhotosWidgetBundle: WidgetBundle {
    var body: some Widget {
        OfficeWidget()
        PhotoWidget()
    }
}
