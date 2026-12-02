echo 'parsoid ', ( MediaWiki\MediaWikiServices::getInstance()->getMainConfig()->get( 'UseParsoidParser' ) ? 1 : 0 ), "\n";
foreach ( [ 'Lingo', 'NumerAlpha', 'SemanticDrilldown', 'SemanticMediaWiki' ] as $canastaExtension ) { if ( MediaWiki\Registration\ExtensionRegistry::getInstance()->isLoaded( $canastaExtension ) ) { echo "loaded $canastaExtension\n"; } }
