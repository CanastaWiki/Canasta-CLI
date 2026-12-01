echo 'parsoid ', ( MediaWiki\MediaWikiServices::getInstance()->getMainConfig()->get( 'UseParsoidParser' ) ? 1 : 0 ), "\n";
foreach ( [ 'Description2', 'Lingo', 'NumerAlpha', 'SemanticDrilldown', 'SemanticMediaWiki', 'WatchAnalytics' ] as $canastaExtension ) { if ( MediaWiki\Registration\ExtensionRegistry::getInstance()->isLoaded( $canastaExtension ) ) { echo "loaded $canastaExtension\n"; } }
