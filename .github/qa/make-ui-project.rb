require 'xcodeproj'
require 'fileutils'

directory, template = ARGV
path = File.join(directory, 'MacReconnectQA.xcodeproj')
source = File.join(directory, 'OpenTests.swift')
File.write(source, File.read(template).sub('__QA_DIRECTORY__', directory.dump))

project = Xcodeproj::Project.new(path)
target = project.new_target(:ui_test_bundle, 'OpenTests', :osx, '26.0')
target.add_file_references([project.main_group.new_file(source)])
target.build_configurations.each do |config|
  config.build_settings.merge!(
    'SWIFT_VERSION' => '5.0',
    'GENERATE_INFOPLIST_FILE' => 'YES',
    'PRODUCT_BUNDLE_IDENTIFIER' => 'com.example.anj-native-open-qa',
    'CODE_SIGN_IDENTITY' => '-',
    'CODE_SIGN_STYLE' => 'Manual',
    'SKIP_INSTALL' => 'YES',
  )
end
project.save

scheme = Xcodeproj::XCScheme.new
scheme.configure_with_targets(nil, target)
scheme.save_as(path, 'MacReconnectQA', true)
